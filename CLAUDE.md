# RawLidarProcessor: notes for Claude

Build steps: `docs/BUILD-WINDOWS.md` and `docs/BUILD-MAC.md`. Changes made on Windows go in `docs/MAC-PORT-LOG.md`.

## No personal information in this repository (the owner's strict rule)

This repository is public, and a pushed commit can stay readable even after it is removed from the branch. Nothing in
it may identify the owner: no real name, personal or work e-mail, employer, computer or user name, home-folder path,
device serial, scan-site or client name, address, location, key or token. This covers the author and committer of each
commit, commit messages, file contents and names, tags, release notes, and the metadata of images and documents.

### Before the first commit in any clone (Windows especially)

A work PC often has a real name and a work e-mail in its global git settings, and git uses them without asking. Set the
public identity in this clone. Do not change the global settings:

```
git config --local user.name "sovnode"
git config --local user.email "4245724+sovnode@users.noreply.github.com"
git config --local user.useConfigOnly true
git config user.name
git config user.email
```

The last two commands must print `sovnode` and the no-reply address. If they print anything else, stop.

### Commit in UTC

- PowerShell: `$env:TZ = 'UTC'; git commit ...`
- Git Bash and macOS: `TZ=UTC git commit ...`

### Before every push

1. `git fetch origin`
2. `git log origin/main..HEAD --format="%h | %an <%ae> | %cn <%ce> | %ad | %s%n%b"`: every new commit must show only the
   identity above and `+0000`.
3. `git diff origin/main HEAD`: read it for the items listed above. Call test data "the 3-minute test scan", never by
   the place it was scanned, and describe computers in general terms ("an 8-core laptop"), not by model or owner.
4. If anything is wrong, do not push. Fix the commit first. If it was already pushed, stop and tell the owner straight
   away: a new commit or a force-push does not remove it from GitHub.

Commits by the upstream LidarCamera360 authors keep their own names; leave them as they are.

### Old clones

Never push, merge or pull from a clone made before 22 December 2026. Save local work as a patch, make a fresh clone,
set the identity, and apply the patch there.
