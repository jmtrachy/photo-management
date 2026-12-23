---
name: cleanup-worktrees
description: Remove local git worktrees (and their branches) for photo-management whose GitHub PR has been merged. Safe to run any time; skips anything with uncommitted or unpushed work.
disable-model-invocation: true
---

# Clean up merged worktrees

Run every command from the **main checkout**, `/Users/james/dev/photo-management`. Never run them from inside a worktree you're about to remove.

## 1. Find candidates

Run `git worktree list --porcelain`. A worktree is a candidate when it is **not** the main checkout and either:

- its branch starts with `JT/`, or
- its path matches `../photo-management-*`

Leave every other worktree alone and don't mention it.

## 2. Look up each candidate's PR

```
gh pr list --head <branch> --state all --json number,state,url --limit 1
```

GitHub squash-merges PRs, so `git branch --merged` won't detect a merged branch. Use the PR's state.

## 3. Decide what to do with each one

Check each candidate in this order and stop at the first rule that matches:

| Condition | Action |
|---|---|
| Uncommitted changes (`git -C <path> status --porcelain` prints anything) | **Skip.** Report it as "has uncommitted changes". |
| PR state `MERGED`, and `git -C <path> log @{u}..HEAD --oneline` prints anything (commits never pushed after the PR) | **Skip.** Report it as "has unpushed commits". |
| PR state `MERGED` | **Remove** (step 4). |
| PR state `CLOSED` (closed without merging) | **Skip.** Report it as "PR closed without merging: remove by hand if abandoned". It might be reopened. |
| PR state `OPEN` | **Skip** without comment. Work is in progress. |
| No PR | **Skip.** Report it as "no PR". |

Never use `--force` on `git worktree remove`. If removing fails, report the error and move on.

## 4. Remove a merged worktree

```
git worktree remove <path>
git branch -D <branch>                         # -D because squash merges look unmerged to git
git ls-remote --exit-code --heads origin <branch> && git push origin --delete <branch>
```

The remote branch is deleted only if it still exists. GitHub may already have deleted it on merge.

Afterwards run `git worktree prune` and `git fetch --prune origin` once.

## 5. Report

Print one line for each candidate:

- removed: path, branch, PR number
- skipped: path, branch, and the reason

If there were no candidates, say "Nothing to clean up."
