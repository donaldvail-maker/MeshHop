# Who commits as what

This repo is public. Every commit uses the committer's own handle, never a shared identity and never a real name or
personal email address.

```
git config user.name  "<your handle>"                                   # owner or partner
git config user.email "<id>+<login>@users.noreply.github.com"           # from github.com/settings/emails
```

No GitHub noreply address handy? Use `<handle>@meshhop.invalid`. Do not make up a `name@users.noreply.github.com`
address: GitHub credits it to whatever account owns that name (the old `MeshHop Dev` commits are shown on GitHub as made
by an account called `Meshterm`). A Claude commits under the handle of the person it works for.

Run `git config` without `--global` on a shared Pi. Check with `git log -1 --format='%an <%ae>'`.
The full write-up and the shared task log changes live in the BandWagon repo (`docs/GIT-IDENTITY.md`).
