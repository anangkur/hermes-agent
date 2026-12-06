# Local patches

`local` is the branch this machine runs. It is `upstream` at a release tag plus the
commits below, and nothing else. Rebuild it, do not commit on `main`.

## Layout

| Branch / tag | Purpose |
| --- | --- |
| `main` | Untouched mirror of `NousResearch/hermes-agent`. Fast-forward only. |
| `fix/disk-cleanup-tracked-tmp-race` | Sent upstream: https://github.com/NousResearch/hermes-agent/pull/165077 |
| `feat/kanban-veto-hooks` | Kanban veto hooks, vendored from `dellanio/hermes-kanban-empowered`. |
| `local` | Release tag + the two commits above. Tagged `local-v<release>`. |
| `rescue/v0.23.0-local` | Local only, never pushed. Snapshot of the uncommitted v0.23.0 overlay; holds obsolete WhatsApp edits. Delete when no longer needed. |

Remotes: `origin` is `NousResearch/hermes-agent`, `fork` is `anangkur/hermes-agent`.
`origin` must stay the official repo: `source_check._read_checkout` reads the repository from
`origin`'s URL, and a fork URL makes release channels fail to resolve (HTTP 404). Push to `fork`.

## Why `local` exists

The upstream updater is release-pinned on the `stable` channel. `hermes_cli/update_cmd.py`
(`_move_checkout_to`) checks out the release commit when the compare ref is not
`origin/<branch>`, so an update leaves the checkout detached at the tag. Local commits
survive because `local` contains that tag commit as an ancestor.

## After `hermes update`

1. Check the new release: `git -C ~/.hermes/hermes-agent log -1 --oneline`.
2. `git switch local` — restores the patched tree, no conflict work.
3. Rebase the patch commits onto the new tag:

   ```sh
   git switch -C local <new-tag>
   git cherry-pick <fix-sha> <feat-sha>
   ```

   Resolve conflicts against the new upstream context, then re-run the checks below.
4. Tag and push: `git tag local-v<release> && git push -f origin local --tags`.

## Before each rebuild

```sh
export PATH=... # ruff via uvx, see note
HERMES_PYTHON=$PWD/.venv/bin/python scripts/run_tests.sh \
  tests/hermes_cli/test_kanban_veto_hooks.py \
  tests/plugins/test_disk_cleanup_plugin.py
ruff check --config ruff.toml $(git diff --name-only <release>)
```

Two host quirks:

- `lefthook` pre-commit shells out to `just`, which this host does not have. Run `ruff`
  manually, then `git commit --no-verify`.
- `tests/plugins/test_disk_cleanup_plugin.py::TestGitWorktreeFilesNeverCleaned` and three
  kanban tests fail on an unmodified tag here because the checkout sits inside
  `HERMES_HOME`. Confirm against a clean worktree before blaming a patch.

## Syncing the fork

`fork/main` is what a future upstream PR branches from. Keep it current:

```sh
git fetch origin main
git switch -C main origin/main && git push -f fork main
```

`hermes update --check` reports "This checkout is newer than the selected release" while
the install sits on `local`. That is expected: the check compares HEAD with the newest
stable tag. Rebuild only when a new tag exists.

## Upstream status

- Disk-cleanup tmp race: PR open, awaiting review.
- Kanban veto hooks: held locally. Upstream hooks are observers that run after the commit
  and ignore their return value, so a plugin needs a pre-write hook to hold a transition.
  `claim_review_task()` is not hookable yet; report as an upstream issue.
