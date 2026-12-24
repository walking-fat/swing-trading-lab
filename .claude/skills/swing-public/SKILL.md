---
name: swing-public
description: Publish or update the public copy of swing-trading-assistant (the scrubbed portfolio repository on GitHub). Run by the coordinator. Use when the owner types /swing-public, asks to push, update or refresh the public repo, or asks what is private and what is public.
---

# Public copy

The private repository `origin` is the operating repository. The public repository is a scrubbed copy of `main`, built by [tools/public/export_public.sh](../../../tools/public/export_public.sh) and pushed by [tools/public/push_public.sh](../../../tools/public/push_public.sh). This skill sets the order of steps; the script headers say what the build and the push check.

## Standing rules (owner, 2026-12-23)

- **Private stays private.** Owner decisions, the work board, hand-off notes, review notes, strategy specs and studies and release history never go public. The list is `tools/public/rules/private-paths.txt`. A new document with strategy reasoning, results or account plans goes under `docs/`, which is private by default; only `docs/architecture-and-operations.md` is public there. Under `backend/docs/` only the domain model, the safety scenario catalog, `decisions/` and `setup/` are public.
- **Only `main` is published.** A branch is merged by the coordinator first. A build from any other ref is a preview and is never pushed.
- **Clean before every push.** Run [swing-clean](../swing-clean/SKILL.md) first, every time.
- **`origin` history is never rewritten** for the public copy. That keeps public commit ids stable, so every update is a normal push.
- **Changing `tools/public/rules/`** changes the public commit ids when the rule touches commits that are already public. That needs the owner's yes and a force push of the public repository. The build says when this is the case.
- **Every push needs the owner's yes** in the coordinator thread, after the summary in step 5. The yes is for one build, named by its copy id.
- **A new public document needs the owner's yes.** Every file that is not plain code must be on [tools/public/checks/public-documents.txt](../../../tools/public/checks/public-documents.txt). Add a path only after the owner approved that file, and record the yes in docs/owner-decisions.md.
- **Only `make public-push` pushes.** Never run `git push` in the public copy, never pass `--no-verify`, and never add the public remote to this checkout.
- **A check that fails is not worked around.** Remove the value at the source. A value goes on [tools/public/checks/identifier-allow.txt](../../../tools/public/checks/identifier-allow.txt) only when it identifies nobody (that file is public).

## Steps

1. **Clean.** Run the swing-clean skill in the main checkout and apply what the owner approves. Committed deletions it proposes (dead scripts, duplicate docs) are merged to `main` before continuing.
2. **Check.** `make sync-check` is clean and `main` is pushed to `origin`.
3. **Build.** `make public-export`. It writes `../swing-trading-lab` and stops if a secret, a host identifier, a private path, a document that is not on the approved list, or an address, email or account id is left. Do not work around a failure: fix the rule or the source, then build again.
4. **Read what is new.** The build cannot judge meaning, so one fresh reader does. Start one subagent with no context from this session, read-only. Give it the path `../swing-trading-lab`, the range `origin/main..main`, and the "Public copy" section of docs/owner-decisions.md as the list of what is private. It reads every new commit message and every added line (`git log -p --diff-merges=separate origin/main..main`, so that what enters in a merge commit is shown) and returns the exact lines it doubts, each with commit and file: owner quotes or decisions, account sizes or dollar figures, results or P&L, strategy reasoning, anything about real accounts or people. It returns lines, not a verdict. Each doubted line goes to the owner in step 5; the coordinator does not wave one through.
5. **Summarise for the owner.** `make public-push` with no `CONFIRM` pushes nothing and prints the copy id, the new commits, the size of the change, the documents new to the public copy and the new or moved `deployed/*` tags by name. Send that with the reader's doubted lines (or "the reader doubted nothing"), and ask for the yes for that copy id.
6. **Push.** `make public-push CONFIRM=<copy id>`. It refuses a stale build, a preview, a copy whose commits or `deployed/*` tags changed after the build, a wrong remote and anything that is not a plain addition of commits, then pushes `main` and the `deployed/*` tags and checks that the public repository matches.
7. **Verify.** The push ends with `push: OK`. Open the repository page and check that the README renders. `make sync-check` then shows nothing waiting under "public".

## First push only

- Create the empty public repository under the owner's account (name `swing-trading-lab`, no README, no license: the copy brings its own), with the owner's yes.
- `git -C ../swing-trading-lab remote add origin <its URL>` (the URL in `tools/public/checks/public-remote.txt`), then step 5.
- On GitHub, set the description and topics. Do not enable Actions or add secrets.

## If the build says the copy does not extend the old one

A rule file or old history changed. Stop and tell the owner which rule changed. With the owner's yes: move `../swing-trading-lab` aside, build again, add the remote, and push with `FORCE=1 make public-push CONFIRM=<copy id>`.
