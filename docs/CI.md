# Vibepollo patch pipeline: CI/release automation

Scope: `emilwojcik93/Vibepollo` (public fork). Implements PLAN sections 4.2, 4.3, 4.7, 5.2, 5.4, 5.5, 9.3
and the producer side of `CONTRACT.md` (v1). Everything here lives on the `automation` branch (default
branch of the fork); build branches `build/<tag>-n<N>` are generated, never edited by hand.

## 1. Flow

```
cron (hourly 07-11 UTC + 6-hourly)            manual: workflow_dispatch (tag, dry_run, override_hold, force_rebuild)
        |
  upstream-watch / resolve   (contents:read)
        |  list Nonary/Vibepollo releases -> numeric, published, non-draft -> newest
        |  deref annotated tag -> commit SHA; compare with upstream-seen.json (moved tag = HALT + alert)
        |  fingerprint patches/series; plan: build | rerun | noop | hold | halt
        v
  upstream-watch / prepare   (environment build-push; GITHUB_TOKEN contents:write for upstream-seen.json only)
        |  fetch tag (verify SHA again) -> git am --3way series (pinned identity/dates, reproducible)
        |  guard: patches may not touch gitlinks, .gitmodules, .github/, VHF contract pins
        |  strip every upstream workflow except ci-windows.yml; add wrapper + .vp-ci/ + build-meta.json
        |  push build/<tag>-nN with the GitHub App token  ----> push event starts the wrapper
        v
  patched-windows-release.yml  (on the build branch)
     validate  (contents:read)   regex-check ref + metadata, recompute versions, ancestry check
     build     (actions:read, contents:read)   uses ./.github/workflows/ci-windows.yml, secret-free inputs, tests ON
     package   (no permissions)  msiinfo: MSI ProductVersion window gate, custom-action table, preview manifest
     publish   (contents/attestations/id-token:write; dry_run=false only)
               stage -> manifest.json + SHA256SUMS -> actions/attest -> self-verify like a consumer
               -> DRAFT release + upload -> digest check -> publish -> gh release verify
     notify    (actions:write)   dispatches notify.yml on automation (issue + GChat)
```

### Why the build starts from a push, not from `workflow_dispatch`
A workflow_dispatch needs the workflow file to be registered on the default branch; `patched-windows-release.yml`
exists only on build branches (it must live in the tree that `ci-windows.yml` checks out). Pushing the branch with an
App token (App tokens, unlike `GITHUB_TOKEN`, trigger workflows) starts the run bound to the exact pushed commit.
`workflow_dispatch` stays in the wrapper only for manual re-runs on an already-registered workflow. Retries of failed
builds use `gh run rerun --failed` (planned by `plan_build.py`, at most 3 attempts in total per build branch, counted with the run `attempt` field because a re-run keeps the run id; then `stuck` + alert).

## 2. Files (branch `automation`, owned by the CI/Release Engineer)

| Path | Purpose |
|---|---|
| `.github/workflows/upstream-watch.yml` | poll, plan, create + push `build/*` branch, record `upstream-seen.json`, re-run failed builds |
| `ci/wrapper/patched-windows-release.yml` | TEMPLATE copied into each build branch as `.github/workflows/patched-windows-release.yml` |
| `.github/workflows/notify.yml` | one alert issue (label `automation-alert`) + sanitized GChat post |
| `.github/workflows/rot-matrix.yml` | apply the series to the last 5 upstream releases (weekly, and on patch changes) |
| `.github/workflows/keepalive.yml` | weekly re-enable of scheduled workflows + dead-man check (3 days) |
| `.github/workflows/ci-selftest.yml` | pytest + actionlint + zizmor on every change to `ci/` and `.github/` |
| `.github/dependabot.yml` | weekly updates of SHA-pinned actions |
| `ci/*.py` | helpers (all stdlib, python3 >= 3.8), copied to `.vp-ci/` in build branches |
| `ci/tests/` | pytest suite (malicious tag fixtures in `ci/tests/fixtures/releases.json`) |
| `ci/rot-known-fail.txt` | upstream tags the series is known not to apply to (explicit, short) |

Helpers: `vpcommon` (regexes, safe `$GITHUB_OUTPUT` writer), `validate_tag`, `select_release`, `deref_commit`,
`version_map`, `series` (series parser + fingerprint), `policy` (strict `policy.yml` reader), `lock_update`,
`plan_build`, `apply_series`, `assemble_build`, `sensitive_paths`, `wrapper_params`, `stage_assets`, `msi_summary`,
`manifest_gen` (manifest + SHA256SUMS), `notify_text`, `rot_matrix`.

### Interfaces expected from the Patch Engineer (`automation` branch)
* `patches/series`: one patch path per line relative to `patches/`, `#` comments; optional `# group: NAME` lines
  assign groups (default group `posture`). `series_sha256` covers the series file and every patch body (see `ci/series.py`).
* `policy.yml` exactly as CONTRACT section 5 (parsed by `ci/policy.py`; unknown shapes fail closed).
* `upstream-seen.json` (renamed from `upstream.lock`, which the Patch Engineer uses for the reference pin of the series): JSON schema 1 written by `ci/lock_update.py` (documented in that file). The first commit recorded
  for a tag is authoritative; an empty/absent file is valid.
* `tools/apply-series.sh` / `tools/rot-matrix.sh` are NOT used by CI; `ci/apply_series.py` and `ci/rot_matrix.py`
  implement the same steps with pinned identity/dates so the build tip SHA is reproducible and with a conflict report.

## 3. Versioning (ADR-3, PLAN 5.5)

| item | value for upstream `X.Y.Z`, rebuild `N` |
|---|---|
| release tag | `X.Y.Z-vp.N` |
| build branch | `build/X.Y.Z-nN` |
| `release_version` | `X.Y.(Z+1)-alpha.N` (N 1..29), `-beta.(N-29)` (30..58), `-rc.(N-58)` (59..87) |
| MSI ProductVersion | `X.Y.(100*(Z+1)+ORD).0`, ORD = N / 30+k / 60+k |

Example: `2.20.0`, N=1 -> `2.20.1-alpha.1` -> `2.20.101.0`, strictly between upstream `2.20.99.0` and the next upstream
`2.20.199.0`. Limits: X,Y <= 255, Z+1 <= 654, N <= 87.

**Mandatory release gate** (live incident: `2.20.0-posture.1` -> `2.20.90.0` < `2.20.99.0` destroyed an install):
`package` job reads the built MSI with `msiinfo export <msi> Property` and fails unless
`upstream(X.Y.Z) < ProductVersion == build.msi_product_version < upstream(X.Y.(Z+1))`. The computed values are written to
`manifest.json` (`build.version`, `build.msi_product_version`). `wrapper_params.py` additionally refuses any build whose
metadata disagrees with the version mapper. Unit tests cover all 87 values of N against the neighbouring upstream versions.

## 4. Security model

* Top-level `permissions: {}` everywhere; per-job minimum (see flow). The build job and the unprivileged `package` job
  have no write scope, no `id-token`, no secrets. Only `publish` has `contents/attestations/id-token: write`.
* Every third-party action pinned by full SHA with a version comment (`test_workflows.py` enforces; Dependabot updates
  `.github/workflows`; the wrapper template pins are kept in sync by the same test).
  Pins in use: checkout v7.0.1, upload-artifact v7.0.2, download-artifact v8.0.2, attest v4.2.2, create-github-app-token v3.3.0.
* Untrusted strings (tags, branch names, release ids, inputs) are regex-validated (`vpcommon`), passed through `env:`
  and never interpolated into `run:` (a test scans all workflows for `${{` inside `run:`). Error messages never echo values.
  Malicious fixtures: `$(id)`, backticks, newlines, `../`, unicode digits, bidi override, oversize numbers.
* Triggers: `schedule`, `workflow_dispatch`, `push` on `build/**` / `ci-trial/**` only. No `pull_request_target`, no
  `workflow_run`, no comment triggers (tests enforce). All privileged workflows refuse to run off `refs/heads/automation`
  (the wrapper refuses anything except `build/**` and `ci-trial/**`).
* Build branches never contain upstream workflows except the reusable `ci-windows.yml` (`assemble_build.py` strips the
  rest): upstream `push`-triggered workflows would otherwise run in our repository on every pushed build branch.
  Patches that touch `.github/`, `.gitmodules`, submodule gitlinks or the VHF contract pin file are rejected.
  The only edit of upstream's `ci-windows.yml` is the feed's own build-speed overlay (`ci/overlay_ci_windows.py`,
  section 6): applied by `assemble_build.py`, hashes recorded in `build-meta.json`, re-derived and compared by `validate`.
* Branch push credentials: `actions/create-github-app-token` with `PUSH_APP_ID` / `PUSH_APP_PRIVATE_KEY`,
  scoped to this repository with `contents:write` + `workflows:write`. If either is missing the job fails with an explicit
  message; there is deliberately no fallback to `GITHUB_TOKEN` or any other credential. Keep the key as an
  **environment** secret of `build-push` restricted to the `automation` branch, so workflows on `build/*` can never read it.
* Moved upstream tag vs `upstream-seen.json` = HALT (job fails, issue + chat alert, nothing built).
* Secret-free upstream inputs: `build_only=false, daily_unsigned=false, daily_validation_only=false, release_channel='',
  release_tag='', publish_symbols=false, upload_symbols_artifact=false, require_signpath_signing=false,
  require_truehdr_runtime=true (public release, no token), release_artifact_retention_days=7, build_tests=true`.
  Never dispatched on a tag ref (the wrapper refuses non-branch refs).
* Sensitive-path report/gate (R-SEC-5): `sensitive_paths.py` lists upstream files changed since the LAST BUILT upstream tag
  (else the previous release) under `.github/`, `packaging/`, `cmake/`, `src_assets/windows/`, `third-party/`, `scripts/`,
  `.signpath/`, WiX/installer/driver files (`.wxs .wxi .wxl .vbs .ps1 .bat .cmd .inf .cat .cmake`), lockfiles/package.json,
  CMakeLists.txt, `.gitmodules`, and network/crypto code (`src/nvhttp*, rtsp*, confighttp*, httpcommon*, stream*, crypto*,
  network*, upnp*, webrtc*`). **Default = report only** (Owner decision: fully automatic installs): a `::warning::` line and a
  run-summary section list the files, the release notes carry a "SENSITIVE UPSTREAM PATHS TOUCHED" bullet and
  `manifest.json` has the key `sensitive_paths_touched {since, count, paths[<=50], enforced}`. Setting the repository variable
  `ENFORCE_SENSITIVE_GATE=true` (one variable) routes only such releases to environment `release-approval`; everything else
  uses `release-auto`. `GITHUB_TOKEN` cannot read environment protection rules, so the Owner must make sure
  `release-approval` really has a required reviewer before enabling enforcement.
* `ci-windows.yml` is the only upstream workflow kept in a build branch; `assemble_build.py` and `wrapper_params.py` fail
  closed unless its `on:` block is exactly `workflow_call` (an upstream edit adding push/dispatch/schedule triggers stops the
  pipeline instead of running unattended upstream code).
* `release-provenance.json` from upstream's finalize job is mandatory: the staged installer hash, the standalone MSI hash and
  the ProductVersion must match its `embedded_msi` record (`verified` and `upgrade_table_verified` true); the hash and
  versions are recorded in `manifest.json` (`installer_embeds`). The provenance is produced by the same untrusted build, so
  this proves consistency with upstream's own check, not independent extraction of the MSI from the bootstrapper.
* Immutable releases are checked BEFORE the draft is created (`GET /repos/{repo}/immutable-releases`; if `GITHUB_TOKEN`
  cannot read it, the repository variable `IMMUTABLE_CONFIRMED=true` is required) and a pre-existing tag without a release
  aborts the job, so the tag name is never burnt on a mutable release. The post-publish `gh release verify` + API
  `immutable == true` assertion stays and also runs on re-runs of an already published release.
* State ordering: `upstream-seen.json` (pin + planned build) is committed and pushed to `automation` BEFORE the build
  branch is pushed; a failed lock push fails the job and alerts. A recorded build whose branch push then failed shows up as
  `stuck` (no run found) and alerts every poll; a published release without a state entry is also `stuck`, never a silent noop.
  The file is pre-seeded with the 2.20.0 and 2.20.1 pins so a first-seen tag can never be silently re-pointed.
* Tags are canonical only (no leading zeros: `2.20.00`, `02.20.0` rejected); upstream tags that cannot be mapped to an MSI
  version (X/Y > 255, Z+1 > 654) are skipped by selection instead of blocking newer buildable releases.
* First automatic run: selection returns the NEWEST eligible upstream release only (today `2.20.1` -> `2.20.1-vp.1`,
  build `2.20.2-alpha.1`, MSI `2.20.201.0`); older releases are never backfilled unless dispatched with an explicit `tag`.
* Release assets: `VibepolloSetup.exe`, `Vibepollo.msi`, `SHA256SUMS` (installer, MSI, provenance, manifest; not itself,
  not the bundle), `manifest.json` (schema 1 plus additive keys `msi` and the extra asset `release-provenance.json`),
  `attestation.sigstore.json` (one bundle covering installer, MSI, SHA256SUMS, manifest). Release created as draft,
  `--prerelease --latest=false`, published after every digest matches. Consumers should ignore unknown manifest keys.
* The publish job verifies its own attestation with `gh attestation verify ... --signer-workflow
  <repo>/.github/workflows/patched-windows-release.yml --source-ref refs/heads/build/<tag>-n<N> --deny-self-hosted-runners`
  before the release exists, and `gh release verify` + `verify-asset` after publishing (fails the job loudly when
  immutable releases are not enabled; consumers fail closed in that case).
* Untrusted binary parsing (msiinfo on the upstream-built MSI) runs only in the unprivileged `package` job; its JSON
  summary is size-limited, ASCII-sanitized and re-validated in the publish job before it is embedded in the manifest.

### Push credential for `build/*` branches: App token OR deploy key (and the manual path)
The `prepare` job needs ONE credential that may create branches containing workflow files:
* GitHub App: variable `PUSH_APP_ID` + secret `PUSH_APP_PRIVATE_KEY` (Contents RW, Workflows RW, this repo only), or
* a write **deploy key** of this repository: secret `PUSH_DEPLOY_KEY` (the SSH private key). The job writes it with mode 600
  to `$RUNNER_TEMP`, pushes with `IdentitiesOnly=yes`, `StrictHostKeyChecking=yes` and a `known_hosts` built from
  `gh api meta --jq .ssh_keys` (TLS), and always removes the files afterwards.
Both live in environment `build-push` (deployment branch `automation` only). If both exist the App is used. If neither is
configured the job fails with an explicit message; there is no fallback to `GITHUB_TOKEN`.

**First release / manual path (break glass):** run `tools/prepare-build-branch.sh` (or `python ci/prepare_build_branch.py`) on
the operator machine from a clean checkout of `automation`. It does exactly what `prepare` does (newest eligible upstream
release or `--tag`, validation, tag dereference, moved-tag pins, plan, apply the series, strip upstream workflows, check that
`ci-windows.yml` is `workflow_call` only, assemble the wrapper) and then records `upstream-seen.json` (local commit), pushes
that commit to `automation` and pushes `build/<tag>-nN` with the operator's own git credentials (ssh remote `fork`). Only those
two `git push` calls need credentials; the GitHub API reads are anonymous. `--dry-run` prints the branch name, tip and tree hash
and stops before touching anything. Subsequent automation needs credential X (App token or deploy key, both supported).

## 5. Operations

| Task | How |
|---|---|
| Dry run of the whole resolve/apply/assemble path | Actions -> Upstream Watch -> Run workflow, `dry_run=true` (needs no App credentials) |
| Build a specific upstream release | `tag=X.Y.Z` (manual runs ignore the "older than newest seen" rule) |
| Pause | `policy.yml: hold: true` or repository variable `HOLD=true`; `override_hold=true` for one run |
| Rebuild with an unchanged series | `force_rebuild=true` -> next `N` |
| Series changed (new commit in `patches/`) | next scheduled/manual run sees a new `series_sha256` -> new `N` automatically |
| Build failed | automatic `gh run rerun --failed` until 3 attempts in total (run `attempt` field), then `stuck` alert every poll until fixed; a green/cancelled run without a release is `stuck` immediately |
| Patch conflict | run summary + artifact `conflict-report` (failing patch, conflict hunks); fix patches on `automation` |
| Moved upstream tag | investigate; to accept the new commit remove the tag entry from `upstream-seen.json` deliberately |
| Verify a release by hand | `gh release verify <tag> -R emilwojcik93/Vibepollo`; `gh attestation verify VibepolloSetup.exe -R emilwojcik93/Vibepollo --signer-workflow emilwojcik93/Vibepollo/.github/workflows/patched-windows-release.yml --source-ref refs/heads/build/<tag>-n<N> --deny-self-hosted-runners` |
| Local checks | `python -m pytest ci/tests`; `actionlint`; `zizmor .github/workflows` |

Alerts: failures open or comment on ONE issue labelled `automation-alert` (Issues must be enabled in the repo settings;
done for this fork) and, when the secret `GCHAT_WEBHOOK_URL` exists, post a sanitized one-line message
(webhook URL goes through curl `-K -` on stdin, never argv). Missing secret = silent skip.

## 6. Optimization findings (measured from run 45043583952 / 45043834012, windows-2022, public runner)

| Observation | Number | Decision |
|---|---|---|
| `Build Windows` without tests (build_tests=false) | 1534 s (25.6 min) | baseline |
| `Build Windows` with tests (build_tests=true: test targets + ctest) | 2608 s (43.5 min) + 192 s driver-safety tests | tests ON is required for releases; +~21 min. Dry runs may set `tests=false` |
| Checkout incl. recursive submodules | 177-187 s | no safe cache; shallow already |
| setup-msys2 (cache: true) | 121-129 s | already cached by upstream |
| setup-node npm | ~10 s | already cached |
| Packaging jobs (Package Windows + Finalize, bootstrapper) | 23 s + 33 s | negligible; no action |
| Artifact retention | 7 days for everything we upload; upstream's hard-coded installer-stage artifact: 1 day | set in wrapper; repo-wide log retention can also be reduced in Settings |

* **Actions caches are branch-scoped**: a cache written by a run on `build/X-n1` cannot be restored by `build/X-n2` (only
  the same branch and the default branch are readable). Because every build lives on a fresh branch, upstream's msys2/npm
  caches do not help us across builds and a ccache stored from a build branch would never be reused.
* **ccache: implemented 2026-12-03 as the build-speed overlay `speed-1`** (`ci/overlay_ci_windows.py`, owner's request:
  faster builds). Measured before: run 47086718013 (2.24.13-vp.1) spent 44 min of 65 in `Build Windows` on the 4-vCPU
  hosted runner. A series patch cannot do this (patches may not touch `.github/`, see section 4), a caller cannot either
  (`env:` does not cross `workflow_call`, upstream has no cache input), so `assemble_build.py --ci-overlay speed-1` edits
  the kept `ci-windows.yml` inside the one assemble commit. What it changes in job `build_windows`:
  * `ccache` joins the MSYS2 package list and becomes `CMAKE_C_COMPILER_LAUNCHER` / `CMAKE_CXX_COMPILER_LAUNCHER`.
  * The cache does not use the Actions cache (branch scoped, see above). It travels as the workflow artifact
    `vp-ccache-Windows` (one tar, 45 days): restored before the compile from the newest **successful push run of
    `patched-windows-release.yml` on a `build/X.Y.Z-nN` branch of this repository**, uploaded again after the compile.
    `ci-trial/*` runs read the cache but are never a source. The token is the job's `github.token` (`actions: read`).
  * `CCACHE_COMPILERCHECK=content` (the toolchain is upgraded on every run; a changed compiler binary misses), no
    `CCACHE_BASEDIR` (no path rewriting, so `__FILE__` and debug info are what an uncached compile produces).
  * Restore, pack and upload are `continue-on-error`: cache trouble gives a cold compile, never a failed release.
  * The portable ZIP steps (build, validate, upload: ~3 min) are switched off; the feed ships MSI + setup only and
    nothing reads `ci-portable-*`.
  * No new action (the upload reuses upstream's own `actions/upload-artifact` pin), no `${{ }}` inside `run:`.
  Trust: a cache hit is an object file taken from an earlier run instead of compiled now. The source is limited to runs
  that could already publish a release (same workflow, `build/*`, success, this repository), so the cache adds no new
  party, but it does add persistence: a compromised release build could poison later ones. Disable with
  `tools/prepare-build-branch.sh --ci-overlay none` (unmodified upstream workflow, cold build) and delete the
  `vp-ccache-*` artifacts if a build is ever in doubt.
  Fail closed: every edit is anchored on text with an exact occurrence count; when upstream changes one of them
  `apply()` raises, `prepare` stops, and the release has to be built with `--ci-overlay none` until the anchors are
  updated. The `validate` job re-derives the file (`git show <upstream commit>:…/ci-windows.yml` + the overlay from `.vp-ci/`) and
  compares it with the branch and with `build-meta.json: ci_overlay.{upstream_sha256,result_sha256}`; without an overlay
  block the file must equal upstream's byte for byte.
  Expected gain: large for a rebuild of the same upstream tag, partial for a new tag (only unchanged translation units
  hit). The first build after the overlay is cold and only fills the cache. Measured on 2026-12-03, upstream 2.24.13
  + 8 patches, hosted `windows-2022` (4 vCPU), tests on:

  | run | cache | whole run | `Build Windows` step | ccache (784 compiler calls) |
  |---|---|---|---|---|
  | 47086718013 (`n1`, no overlay) | none | 65.3 min | 44.2 min | not used |
  | 47100187329 (`n2`, overlay) | cold | 51.8 min | 34.4 min | 225 hits (28.7 %): the tests compile `src/` again |
  | 47109130591 (`n2` again, `workflow_dispatch` `dry_run=true`, nothing published) | from 47100187329 | 26.0 min | 6.7 min | 783 hits (99.9 %) |

  The cache is 0.6 GB (artifact 549 MB), restore 24 s, pack + upload 20 s. Hosted runners differ from run to run
  (`npm install` took 3 min in the first run and 39 s in the second), so the cold-run gain is partly luck; the warm
  figure is the best case (identical sources). What is left of a warm run is not compile time: checkout with
  submodules ~3.5 min, MSYS2 ~2 min, installer safety test ~3 min, web UI (npm + vite) ~4 min inside the build step,
  tests ~4 min, packaging and attestation ~4 min.
* **Not done, on purpose**: tests stay on for releases; `update: true` of setup-msys2 stays (same toolchain as upstream);
  `CMAKE_BUILD_PARALLEL_LEVEL: 6` stays (the hosted runner has 4 vCPU, more jobs do not help); a self-hosted runner is
  not used: section 4 and the consumers verify with `--deny-self-hosted-runners`, a larger GitHub-hosted runner costs
  money. Both are owner decisions.
* `fail-fast` is irrelevant (single-entry matrix, `fail-fast: false` upstream). Superseded builds (a newer upstream
  release arrives while an older one builds) are not cancelled: concurrency is per build branch with
  `cancel-in-progress: false`, so a started build always finishes or fails on its own.
* Schedules: hourly 07:23-11:23 UTC (upstream publishes ~06:30-07:50 UTC) plus 00/06/12/18 UTC; each poll is ~20 s of
  ubuntu time (3 REST calls) and a no-op when nothing is new.
* Keepalive: weekly `PUT /actions/workflows/{file}/enable` (counts as activity; also revives workflows already in state
  `disabled_inactivity`). Unverified in practice (60-day clock cannot be observed in a session).

## 7. Owner actions (manual, once)

See section 9 of the engineer's report; summarized:
1. Merge `automation-ci` content into `automation`, then make `automation` the fork's default branch
   (`gh repo edit emilwojcik93/Vibepollo --default-branch automation`).
2. Create the GitHub App (Contents: Read & write, Workflows: Read & write, Metadata: Read; no webhook, no user access;
   install on this repository only) and store `PUSH_APP_ID` (variable; the App ID or Client ID) and
   `PUSH_APP_PRIVATE_KEY` (secret) in environment `build-push` (deployment branches: `automation` only).
3. Enable immutable releases (Settings -> General -> Releases). If `GET /repos/{repo}/immutable-releases` is not readable with `GITHUB_TOKEN`, also set repository variable `IMMUTABLE_CONFIRMED=true` (the publish job refuses to run without one of the two).
4. Environments `release-auto` (no rules) and, optionally, `release-approval` (required reviewer = Owner, only if
   `ENFORCE_SENSITIVE_GATE=true`). Optional secret `GCHAT_WEBHOOK_URL`.
5. Rulesets (see report), "Require actions to be pinned to a full-length commit SHA", Dependabot alerts.

## 8. Trial result (unknown U1: secret-free `build_only=false` path) - RESOLVED: works

Branch `ci-trial/2.20.0-n0` (upstream 2.20.0 + the reference posture tree + wrapper), run 45049044547 (push trigger,
dry run, tests ON), 17:22:05Z -> 18:13:53Z (51.8 min):

| Job | Result | Time |
|---|---|---|
| validate | success | 8 s |
| build -> Windows (compile, tests, MSI) | success | 48.9 min (2936 s) |
| build -> Select / Sign MSI (noop) / Package Windows / Sign installer (noop) / Finalize | success | 23 s + 33 s |
| package (msiinfo gate) | ProductVersion gate and msiinfo parsing OK; failed later on `manifest_gen` (`bad source_ref`: regex did not accept the `ci-trial/` ref) - fixed, verified locally on the real artifacts | 42 s |
| publish / notify | skipped (dry run) | - |

Facts learned: no secret is needed; artifacts `build-Windows` = {`VibepolloSetup.exe` 47.9 MB, `release-provenance.json`},
`unsigned-msi-package-Windows` = {`Vibepollo.msi` 47.5 MB} (the MSI is already named `Vibepollo.msi`); the MSI embedded in the
bootstrapper is byte-identical to that standalone MSI; `release-provenance.json` carries `assets`, `embedded_msi.sha256`,
`embedded_msi.msi_product_version` (`2.20.101.0`, `setup_file_version 2.20.101.501`); `stage_assets.py` cross-checks all of
them. `permissions: {}` is sufficient for artifact download in the package job. Retention 7 days confirmed.
The publish job (attest, release, verify) cannot be exercised in a dry run and is **untested on a real release**: the
first real release (T-2.10) must be watched.
