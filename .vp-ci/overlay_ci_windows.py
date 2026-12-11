#!/usr/bin/env python3
"""Feed-owned build-speed overlay for upstream ``ci-windows.yml``.

Patches of the series may not touch ``.github/`` (``assemble_build.guard_patch_paths``), and a caller
cannot reach into a reusable workflow: ``env:`` of the wrapper does not cross ``workflow_call`` and
upstream offers no input for a compiler cache.  The only place a build-speed change can live is the copy
of ``ci-windows.yml`` on the build branch.  ``assemble_build.py`` therefore applies this overlay to that
copy inside the one assemble commit, records the SHA-256 of the upstream file and of the result in
``.vp-ci/build-meta.json``, and ``wrapper_params.py`` re-derives the result in the ``validate`` job
(upstream file from the upstream commit + this module) and refuses the run when the file on the branch differs.

What the overlay changes in the ``build_windows`` job (id ``speed-1``):

* compiler cache.  ``ccache`` is added to the MSYS2 package list and set as the C and C++ compiler
  launcher.  Actions caches are branch scoped and every build runs on a new ``build/*`` branch, so the
  cache travels as a workflow artifact (``vp-ccache-<matrix name>``): it is restored from the newest
  successful push run of ``patched-windows-release.yml`` on a ``build/X.Y.Z-nN`` branch of this
  repository and uploaded again after the compile.  Trial branches (``ci-trial/*``) and other workflows
  are never a source.  ``CCACHE_COMPILERCHECK=content`` keys every entry on the compiler binary itself
  (the toolchain is upgraded on every run), and no base-directory rewriting is used, so a cache hit is
  the object the same compiler would have produced for the same preprocessed source and flags.
  Restore and upload may fail without failing the build: the result is a cold compile.
* the portable ZIP (build, validation, upload) is skipped: the feed publishes the MSI and the setup
  executable only and nothing downstream reads ``ci-portable-*``.

Every edit is anchored on text that must occur an exact number of times.  A changed upstream file makes
``apply`` raise instead of producing a half-patched workflow: the release then has to be built with
``--ci-overlay none`` (slow, unmodified upstream workflow) until the anchors are updated.

No new action is introduced: the upload step reuses the ``actions/upload-artifact`` pin already present
in the upstream file.  No ``${{ }}`` expression is placed inside a ``run:`` script.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from typing import Dict, List

import vpcommon as v

OVERLAY_ID = "speed-1"
KNOWN_OVERLAYS = (OVERLAY_ID,)
MARKER = "vp-overlay"
CACHE_ARTIFACT_PREFIX = "vp-ccache-"
CACHE_RETENTION_DAYS = 45

_UPLOAD_PIN_RE = re.compile(r"^\s+uses: (actions/upload-artifact@[0-9a-f]{40}\s+# v[0-9][0-9A-Za-z.\-]*)\s*$", re.M)

_PKG_ANCHOR = "            mingw-w64-${{ matrix.toolchain }}-cmake\n"
_PKG_ADD = "            mingw-w64-${{ matrix.toolchain }}-ccache\n"

_BUILD_STEP_ANCHOR = "      - name: Build Windows\n"
_AFTER_BUILD_ANCHOR = "      - name: Test native AMF lifecycle behavior\n"

_CONFIGURE_ANCHOR = "            -DCMAKE_BUILD_TYPE=Release \\\n"
_CONFIGURE_ADD = ("            -DCMAKE_C_COMPILER_LAUNCHER=ccache \\\n"
                  "            -DCMAKE_CXX_COMPILER_LAUNCHER=ccache \\\n")

_COMPILE_ANCHOR = '          cmake --build build --target all --parallel "$CMAKE_BUILD_PARALLEL_LEVEL"\n'
_COMPILE_BEFORE = "          ccache --zero-stats || true  # vp-overlay\n"
_COMPILE_AFTER = "          ccache --show-stats || true  # vp-overlay\n"

_PORTABLE_IF = ("        if: github.event_name != 'pull_request' && inputs.release_version != '' && "
                "!startsWith(inputs.release_version, '0.0.0') && !startsWith(inputs.release_version, 'v0.0.0')\n")
_PORTABLE_IF_NEW = "        if: false  # vp-overlay speed-1: the feed does not ship the portable ZIP\n"
_PORTABLE_NAMES = ("      - name: Package and validate Windows portable ZIP (CI only)\n",
                   "      - name: Validate Windows portable ZIP with host Python\n",
                   "      - name: Upload Windows portable ZIP (CI only)\n")

_RESTORE_STEP = r"""      # vp-overlay speed-1 (feed tooling, ci/overlay_ci_windows.py): compiler cache from the newest
      # successful release build of this repository.  Never fails the build; a miss is a cold compile.
      - name: Restore compiler cache (vp-overlay)
        shell: pwsh
        continue-on-error: true
        env:
          GH_TOKEN: ${{ github.token }}
          VP_REPO: ${{ github.repository }}
          VP_CACHE_NAME: vp-ccache-${{ matrix.name }}
        run: |
          $ErrorActionPreference = 'Continue'
          $dir = Join-Path $env:RUNNER_TEMP 'vp-ccache'
          New-Item -ItemType Directory -Force -Path $dir | Out-Null
          "CCACHE_DIR=$($dir -replace '\\', '/')" >> $env:GITHUB_ENV
          "CCACHE_MAXSIZE=2G" >> $env:GITHUB_ENV
          "CCACHE_COMPILERCHECK=content" >> $env:GITHUB_ENV
          try {
            $api = "repos/$env:VP_REPO/actions/workflows/patched-windows-release.yml/runs?status=success&event=push&per_page=100"
            $runs = (gh api $api | ConvertFrom-Json).workflow_runs
            foreach ($r in @($runs)) {
              if ("$($r.head_branch)" -notmatch '^build/[0-9]+\.[0-9]+\.[0-9]+-n[0-9]+$') { continue }
              if ("$($r.head_repository.full_name)" -ne $env:VP_REPO) { continue }
              $arts = (gh api "repos/$env:VP_REPO/actions/runs/$($r.id)/artifacts?per_page=100" | ConvertFrom-Json).artifacts
              $hit = @($arts | Where-Object { $_.name -eq $env:VP_CACHE_NAME -and -not $_.expired }) | Select-Object -First 1
              if (-not $hit) { continue }
              $in = Join-Path $env:RUNNER_TEMP 'vp-ccache-in'
              Remove-Item -Recurse -Force -LiteralPath $in -ErrorAction SilentlyContinue
              gh run download "$($r.id)" --repo $env:VP_REPO --name $env:VP_CACHE_NAME --dir $in
              if ($LASTEXITCODE -ne 0) { Write-Host "download from run $($r.id) failed"; continue }
              $tar = Join-Path $in 'vp-ccache.tar'
              if (-not (Test-Path -LiteralPath $tar)) { Write-Host "run $($r.id): no vp-ccache.tar in the artifact"; continue }
              & "$env:SystemRoot\System32\tar.exe" -xf $tar -C $dir
              if ($LASTEXITCODE -ne 0) {
                Write-Host "unpack failed, starting cold"
                Remove-Item -Recurse -Force -LiteralPath $dir -ErrorAction SilentlyContinue
                New-Item -ItemType Directory -Force -Path $dir | Out-Null
                break
              }
              Remove-Item -Recurse -Force -LiteralPath $in -ErrorAction SilentlyContinue
              Write-Host "compiler cache restored from run $($r.id) ($($r.head_branch)), $([math]::Round($hit.size_in_bytes / 1MB)) MB"
              break
            }
          } catch { Write-Host "compiler cache not restored: $($_.Exception.Message)" }
          exit 0

"""

_SAVE_STEPS = r"""      # vp-overlay speed-1: hand the compiler cache to the next build (see ci/overlay_ci_windows.py).
      - name: Pack compiler cache (vp-overlay)
        id: vp-ccache-pack
        shell: pwsh
        continue-on-error: true
        run: |
          $ErrorActionPreference = 'Continue'
          $dir = Join-Path $env:RUNNER_TEMP 'vp-ccache'
          $out = Join-Path $env:RUNNER_TEMP 'vp-ccache-out'
          Remove-Item -Recurse -Force -LiteralPath $out -ErrorAction SilentlyContinue
          New-Item -ItemType Directory -Force -Path $out | Out-Null
          if (-not (Test-Path -LiteralPath $dir)) { Write-Host 'no compiler cache directory'; exit 0 }
          & "$env:SystemRoot\System32\tar.exe" -cf (Join-Path $out 'vp-ccache.tar') -C $dir .
          if ($LASTEXITCODE -ne 0) { Remove-Item -Force -LiteralPath (Join-Path $out 'vp-ccache.tar') -ErrorAction SilentlyContinue; Write-Host 'pack failed'; exit 0 }
          Write-Host "compiler cache packed: $([math]::Round((Get-Item -LiteralPath (Join-Path $out 'vp-ccache.tar')).Length / 1MB)) MB"
          exit 0

      - name: Upload compiler cache (vp-overlay)
        continue-on-error: true
        uses: __UPLOAD_PIN__
        with:
          name: vp-ccache-${{ matrix.name }}
          path: ${{ runner.temp }}/vp-ccache-out/vp-ccache.tar
          if-no-files-found: warn
          retention-days: __RETENTION__
          compression-level: 0
          overwrite: true

"""


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _once(text: str, anchor: str, what: str, count: int = 1) -> None:
    got = text.count(anchor)
    if got != count:
        raise v.ValidationError(f"ci overlay: anchor '{what}' found {got} time(s), expected {count}")


def _job_slice(text: str) -> "tuple[int, int]":
    """Character range of the ``build_windows`` job (from its key to the next job key)."""
    m = re.search(r"^  build_windows:\n", text, re.M)
    if not m or len(re.findall(r"^  build_windows:\n", text, re.M)) != 1:
        raise v.ValidationError("ci overlay: job build_windows not found exactly once")
    nxt = re.search(r"^  [A-Za-z0-9_-]+:\n", text[m.end():], re.M)
    return m.start(), (m.end() + nxt.start()) if nxt else len(text)


def upload_pin(text: str) -> str:
    """The single ``actions/upload-artifact`` pin (sha + version comment) the upstream file already uses."""
    pins = sorted({re.sub(r"\s+#", "  #", p) for p in _UPLOAD_PIN_RE.findall(text)})
    if len(pins) != 1:
        raise v.ValidationError(f"ci overlay: expected one upload-artifact pin in upstream, found {len(pins)}")
    return pins[0]


def apply(text: str, overlay: str = OVERLAY_ID) -> str:
    """Return ``text`` (upstream ci-windows.yml) with the overlay applied.  Raises on any surprise."""
    if overlay not in KNOWN_OVERLAYS:
        raise v.ValidationError("ci overlay: unknown overlay id")
    if "\r" in text:
        raise v.ValidationError("ci overlay: upstream workflow has CR line endings")
    if MARKER in text or "ccache" in text.lower():
        raise v.ValidationError("ci overlay: workflow already carries an overlay or its own ccache setup")
    start, end = _job_slice(text)
    job = text[start:end]
    pin = upload_pin(text)

    for anchor, what in ((_PKG_ANCHOR, "msys2 cmake package"), (_BUILD_STEP_ANCHOR, "Build Windows step"),
                         (_AFTER_BUILD_ANCHOR, "step after the build"), (_CONFIGURE_ANCHOR, "cmake build type"),
                         (_COMPILE_ANCHOR, "cmake --build all")):
        _once(job, anchor, what)
        _once(text, anchor, what + " (whole file)")
    _once(job, _PORTABLE_IF, "portable ZIP condition", 3)
    _once(text, _PORTABLE_IF, "portable ZIP condition (whole file)", 3)
    for name in _PORTABLE_NAMES:
        _once(job, name + _PORTABLE_IF, "portable ZIP step '" + name.strip() + "'")
    # the compile must sit inside the Build Windows step, the configure before the compile
    b, a = job.index(_BUILD_STEP_ANCHOR), job.index(_AFTER_BUILD_ANCHOR)
    c, k = job.index(_CONFIGURE_ANCHOR), job.index(_COMPILE_ANCHOR)
    if not (job.index(_PKG_ANCHOR) < b < c < k < a):
        raise v.ValidationError("ci overlay: anchors are not in the expected order")

    job = job.replace(_PKG_ANCHOR, _PKG_ANCHOR + _PKG_ADD)
    job = job.replace(_CONFIGURE_ANCHOR, _CONFIGURE_ANCHOR + _CONFIGURE_ADD)
    job = job.replace(_COMPILE_ANCHOR, _COMPILE_BEFORE + _COMPILE_ANCHOR + _COMPILE_AFTER)
    job = job.replace(_BUILD_STEP_ANCHOR, _RESTORE_STEP + _BUILD_STEP_ANCHOR)
    save = _SAVE_STEPS.replace("__UPLOAD_PIN__", pin).replace("__RETENTION__", str(CACHE_RETENTION_DAYS))
    job = job.replace(_AFTER_BUILD_ANCHOR, save + _AFTER_BUILD_ANCHOR)
    job = job.replace(_PORTABLE_IF, _PORTABLE_IF_NEW)
    out = text[:start] + job + text[end:]
    if out == text or out.count(MARKER) < 6:
        raise v.ValidationError("ci overlay: nothing was applied")
    return out


def describe(upstream_text: str, overlay: str = OVERLAY_ID) -> Dict[str, str]:
    """Metadata block for build-meta.json."""
    return {"id": overlay, "upstream_sha256": sha256_text(upstream_text),
            "result_sha256": sha256_text(apply(upstream_text, overlay))}


def check_meta(block: object) -> Dict[str, str]:
    """Strict validation of the ``ci_overlay`` block of build-meta.json."""
    if not isinstance(block, dict) or sorted(block) != ["id", "result_sha256", "upstream_sha256"]:
        raise v.ValidationError("bad ci_overlay block")
    if block["id"] not in KNOWN_OVERLAYS:
        raise v.ValidationError("unknown ci overlay id")
    return {"id": block["id"], "upstream_sha256": v.sha256(block["upstream_sha256"], "overlay upstream sha"),
            "result_sha256": v.sha256(block["result_sha256"], "overlay result sha")}


def main(argv: "List[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("workflow", help="upstream ci-windows.yml")
    ap.add_argument("--out", help="write the result here (default: only report)")
    args = ap.parse_args(argv)
    try:
        with open(args.workflow, "r", encoding="utf-8", newline="") as fh:
            text = fh.read()
        result = apply(text)
    except (v.ValidationError, OSError, UnicodeError) as exc:
        return v.fail(f"overlay_ci_windows: {type(exc).__name__}: {str(exc)[:200]}")
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(result)
    print(f"OK overlay={OVERLAY_ID} upstream_sha256={sha256_text(text)} result_sha256={sha256_text(result)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
