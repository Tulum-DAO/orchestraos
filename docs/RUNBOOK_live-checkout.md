# Runbook: run a live service from a deploy checkout, never a seat worktree

A service that people talk to (the native Arturo voice server, for one) runs from **one stable checkout that no
agent owns**: `~/deploy/orchestraos-live`. It does not run from an agent's worktree (`~/wt/<seat>/...`). A seat's
worktrees go when its lineage ends or a disk reclaim removes clean worktrees, and a live process whose checkout is
deleted keeps running on files that are gone until its next restart, then cannot start at all.

## The checkout

- `~/deploy/orchestraos-live` is a plain clone of the repo on `main`, with no local commits and no uncommitted
  changes.
- It moves only by **fast-forward** (`git merge --ff-only <sha>`), and only inside an approved card for that
  service, at the restart step. Never a rebase, a reset or a hand edit.
- Each move is tagged `live-<short sha>` at the commit it moved to. The previous tag is the rollback.
- The service's start command (`services/arturo/native/run.sh`), its environment and `ORCHESTRA_CONFIG` stay as they
  are: only the directory it starts in changes.
- No seat works in it. Builds and tests happen in the seat's own worktree; this checkout only runs code that is
  already merged.

## First move (one time, inside the next approved card for the service)

```bash
git clone --branch main <repo url> ~/deploy/orchestraos-live
cd ~/deploy/orchestraos-live && git merge --ff-only <carded sha> && git tag live-<short sha>
```

Then respawn the service's pane from that directory (the same command as before, with `cd ~/deploy/orchestraos-live`)
and check it by effect: the new process's working directory (`readlink /proc/<pid>/cwd`) is the deploy checkout, and
the service answers its health check.

## Every later move (inside the approved card)

```bash
cd ~/deploy/orchestraos-live
git status --porcelain                    # must print nothing; anything here stops the move
git fetch origin
git merge --ff-only <carded sha>          # refuses anything that is not a fast-forward
git tag live-<short sha>
```

Then respawn the service (its own runbook: a quiet minute, `tmux respawn-pane -k`, never Ctrl-C) and check it by
effect as above.

## Rollback

```bash
cd ~/deploy/orchestraos-live
git checkout --detach live-<previous short sha>
```

Respawn the service, check it, and say on the card that it was rolled back and to which tag. The next forward move
returns the checkout to `main` (`git checkout main && git merge --ff-only <sha>`).

## What a card for the service says

One line: "respawns from `~/deploy/orchestraos-live`, fast-forwarded to `<sha>` (tag `live-<sha>`); rollback =
`live-<previous sha>`."
