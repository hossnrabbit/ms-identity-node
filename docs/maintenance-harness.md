# MSAL maintenance

[Update MSAL](../.github/workflows/maintenance-update.yml) runs every Monday and on demand. It opens one
pull request that upgrades MSAL and includes any source changes the upgrade needs. It never approves or merges.

The only MSAL or Microsoft.Identity.Web package in this repository is `@azure/msal-node`, in
[App/package.json](../App/package.json). If a project file starts using another one, the run fails and asks
for the updater to be extended.

## How a run works

| Job | What it does | Credentials |
|---|---|---|
| `plan` | Finds newer stable versions whose npm metadata, GitHub release and source agree, and whose support table covers every tested Node version. An AI planner proposes one. npm resolves the lockfile. | Read-only token, Copilot |
| `infer` | Tests the dependency-only change. An AI planner reads the results, SDK types and migration guides and decides which files must change. A separate AI implementer writes those edits. | Tests: none. AI: Copilot |
| `repair` | Tests the result. If it fails, the two AI roles get one more attempt. They may drop the edits only if the dependency-only change had passed. | Same |
| `validate` | Rebuilds the candidate from the exact base on Node 20, 22 and 24, limits its scope, runs the tests, reproduces the lockfile and compares production advisories. | Read-only token |
| `publish` | Requires the tree that passed, rechecks the base and open PRs, and opens the PR. Installs and runs nothing from npm. | GitHub App |

- **Skipped (green run):** MSAL is current, no newer release can be verified, an open PR already raises MSAL,
  or the update branch already exists. The run summary gives the reason.
- **Blocked (failed run):** evidence is missing, the tests still fail after the repair attempt, or an
  advisory is new or worse.
- **Earlier version:** if the newest verified release adds or worsens a production advisory, the next older
  verified upgrade is tried once. Test failures do not trigger this.
- **AI edits** are limited to the JavaScript in `App/`, `App/auth/` and `App/routes/`. Tests, workflows
  and these scripts are out of reach.

To propose a version again after closing its PR, delete the `maintenance/msal-node-<version>` branch.

## Node versions

CI tests Node 20, 22 and 24, the versions MSAL Node 7 supports. MSAL Node 7 drops Node 16 and 18. To change
the tested versions, edit `RUNTIMES` in [updater.py](../maintenance/updater.py) and the matrix in
[maintenance-update.yml](../.github/workflows/maintenance-update.yml) and
[sample.yml](../.github/workflows/sample.yml).

## Checks

| Command | Covers |
|---|---|
| `bash maintenance/check.sh` | Locked install, sign-in, callback, consent redirect, delegated Graph and logout |
| `python maintenance/test_updater.py` | Updater rules, offline |

The tests run the real MSAL package and mock the Entra and Graph endpoints. Live sign-in is not tested.

## Setup

1. Allow Copilot CLI to use the Actions job token (`copilot-requests: write`).
2. Create a GitHub App with **Contents** and **Pull requests** write access and install it on this repository only.
3. Create the environment `maintenance-publisher`, restricted to `main`, with the variable
   `MAINTENANCE_APP_CLIENT_ID` and the secret `MAINTENANCE_APP_PRIVATE_KEY`.

The upstream App must be `id4s-sample-maintenance-automation`. The test fork uses its own App, named in the
environment variable `FORK_MAINTENANCE_APP_SLUG`, and never receives upstream credentials.
