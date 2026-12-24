---
name: swing-public
description: Publish or update the public copy of swing-trading-assistant (the scrubbed portfolio repository on GitHub). Run by the coordinator. Use when the owner types /swing-public, asks to push, update or refresh the public repo, or asks what is private and what is public.
---

# Public copy

The private repository `origin` is the operating repository. The public repository is a scrubbed copy of `main`, built by [tools/public/export_public.sh](../../../tools/public/export_public.sh). This skill sets the order of steps; the script header says what the build does.

## Standing rules (owner, 2026-12-23)

- **Private stays private.** Owner decisions, the work board, hand-off notes, review notes, strategy specs and studies and release history never go public. The list is `tools/public/rules/private-paths.txt`. A new document with strategy reasoning, results or account plans goes under `docs/`, which is private by default; only `docs/architecture-and-operations.md` is public there. Under `backend/docs/` only the domain model, the safety scenario catalog, `decisions/` and `setup/` are public.
- **Only `main` is published.** A branch is merged by the coordinator first. A build from any other ref is a preview and is never pushed.
- **Clean before every push.** Run [swing-clean](../swing-clean/SKILL.md) first, every time.
- **`origin` history is never rewritten** for the public copy. That keeps public commit ids stable, so every update is a normal push.
- **Changing `tools/public/rules/`** changes the public commit ids. That needs the owner's yes and a force push of the public repository.
- **Every push needs the owner's yes** in the coordinator thread, after the summary in step 4.

## Steps

1. **Clean.** Run the swing-clean skill in the main checkout and apply what the owner approves. Committed deletions it proposes (dead scripts, duplicate docs) are merged to `main` before continuing.
2. **Check.** `make sync-check` is clean and `main` is pushed to `origin`.
3. **Build.** `make public-export`. It writes `../swing-trading-lab` and stops if a secret, a host identifier or a private path is left. Do not work around a failure: fix the rule or the source, then build again.
4. **Summarise for the owner.** In `../swing-trading-lab`: the new commits (`git log --oneline origin/main..main`, or the full count on the first push), the files changed since the last push (`git diff --stat origin/main main`), and any file new to the public copy that is a document. Ask for the yes.
5. **Push.** `git -C ../swing-trading-lab push origin main`, then `git -C ../swing-trading-lab push origin 'refs/tags/deployed/*:refs/tags/deployed/*'` (about half the `deployed/*` tags are lightweight, and `--follow-tags` does not send those). Never `--force` without the owner's yes for that push.
6. **Verify.** `git -C ../swing-trading-lab status -sb` shows nothing ahead, and `git -C ../swing-trading-lab ls-remote --tags origin 'refs/tags/deployed/*' | grep -vc '\^{}'` equals the local tag count. Open the repository page and check that the README renders.

## First push only

- Create the empty public repository under the owner's account (name `swing-trading-lab`, no README, no license: the copy brings its own), with the owner's yes.
- `git -C ../swing-trading-lab remote add origin <its URL>`, then step 5.
- On GitHub, set the description and topics. Do not enable Actions or add secrets.

## If the build says the copy does not extend the old one

A rule file or old history changed. Stop and tell the owner which rule changed. With the owner's yes: move `../swing-trading-lab` aside, build again, add the remote, and force push.
