"""Build-speed overlay for upstream ci-windows.yml (ci/overlay_ci_windows.py) and its validation."""
import collections
import json
import os
import re

import pytest

import assemble_build as asb
import overlay_ci_windows as ov
import vpcommon as v
import wrapper_params as wp
from test_series_apply_assemble import assemble_args, git, make_ci_dir, write

PORTABLE_IF = ("        if: github.event_name != 'pull_request' && inputs.release_version != '' && "
               "!startsWith(inputs.release_version, '0.0.0') && !startsWith(inputs.release_version, 'v0.0.0')\n")
PIN = "actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a  # v7.0.1"

# The parts of upstream's file the overlay anchors on, in upstream's order and indentation.
UPSTREAM = (
    "name: CI-Windows\n"
    "on:\n"
    "  workflow_call:\n"
    "    inputs: {}\n"
    "jobs:\n"
    "  fetch_vhf_gamepad_release:\n"
    "    runs-on: windows-2022\n"
    "    steps:\n"
    "      - name: Upload verified producer package for Windows build\n"
    f"        uses: {PIN}\n"
    "  build_windows:\n"
    "    runs-on: windows-2022\n"
    "    steps:\n"
    "      - name: Setup Dependencies Windows\n"
    "        uses: msys2/setup-msys2@4f806de0a5a7294ffabaff804b38a9b435a73bda  # v2.30.0\n"
    "        with:\n"
    "          install: >-\n"
    "            git\n"
    "            mingw-w64-${{ matrix.toolchain }}-boost\n"
    "            mingw-w64-${{ matrix.toolchain }}-cmake\n"
    "            mingw-w64-${{ matrix.toolchain }}-gcc\n"
    "\n"
    "      - name: Build Windows\n"
    "        shell: msys2 {0}\n"
    "        run: |\n"
    "          cmake \\\n"
    "            -B build \\\n"
    "            -DCMAKE_BUILD_TYPE=Release \\\n"
    "            -DSUNSHINE_ENABLE_WEBRTC=ON\n"
    '          cmake --build build --target all --parallel "$CMAKE_BUILD_PARALLEL_LEVEL"\n'
    "\n"
    "      - name: Test native AMF lifecycle behavior\n"
    "        run: ./build/native-amf-lifecycle-test.exe\n"
    "\n"
    "      - name: Package and validate Windows portable ZIP (CI only)\n"
    + PORTABLE_IF +
    "        run: cmake --build build --target package_portable\n"
    "\n"
    "      - name: Validate Windows portable ZIP with host Python\n"
    + PORTABLE_IF +
    "        run: python validate.py\n"
    "\n"
    "      - name: Upload Windows portable ZIP (CI only)\n"
    + PORTABLE_IF +
    f"        uses: {PIN}\n"
    "        with:\n"
    "          name: ci-portable-${{ matrix.name }}\n"
    "\n"
    "  package_windows:\n"
    "    runs-on: windows-2022\n"
    "    steps:\n"
    "      - name: Other job\n"
    "        run: echo other\n"
)


def test_overlay_adds_cache_and_skips_the_portable_zip():
    out = ov.apply(UPSTREAM)
    lines = out.split("\n")
    assert "            mingw-w64-${{ matrix.toolchain }}-ccache" in lines
    i = lines.index("            -DCMAKE_BUILD_TYPE=Release \\")
    assert lines[i + 1:i + 3] == ["            -DCMAKE_C_COMPILER_LAUNCHER=ccache \\",
                                  "            -DCMAKE_CXX_COMPILER_LAUNCHER=ccache \\"]
    names = [ln for ln in lines if ln.startswith("      - name: ")]
    order = [n[len("      - name: "):] for n in names]
    b = order.index("Build Windows")
    assert order[b - 1] == "Restore compiler cache (vp-overlay)"
    assert order[b + 1:b + 4] == ["Pack compiler cache (vp-overlay)", "Upload compiler cache (vp-overlay)",
                                  "Test native AMF lifecycle behavior"]
    assert out.count("        if: false  # vp-overlay speed-1") == 3 and PORTABLE_IF not in out
    # other jobs are untouched
    assert out.startswith(UPSTREAM[:UPSTREAM.index("  build_windows:\n")])
    assert out.endswith(UPSTREAM[UPSTREAM.index("  package_windows:\n"):])


def test_overlay_is_deterministic_and_refuses_a_second_pass():
    once = ov.apply(UPSTREAM)
    assert once == ov.apply(UPSTREAM)
    with pytest.raises(v.ValidationError):
        ov.apply(once)
    d = ov.describe(UPSTREAM)
    assert d == {"id": "speed-1", "upstream_sha256": ov.sha256_text(UPSTREAM), "result_sha256": ov.sha256_text(once)}


@pytest.mark.parametrize("needle,repl", [
    ("            mingw-w64-${{ matrix.toolchain }}-cmake\n", "            mingw-w64-${{ matrix.toolchain }}-cmake3\n"),
    ("      - name: Build Windows\n", "      - name: Build for Windows\n"),
    ("            -DCMAKE_BUILD_TYPE=Release \\\n", "            -DCMAKE_BUILD_TYPE=RelWithDebInfo \\\n"),
    ('--target all --parallel "$CMAKE_BUILD_PARALLEL_LEVEL"', "--target all"),
    ("      - name: Test native AMF lifecycle behavior\n", "      - name: Test AMF\n"),
    ("      - name: Validate Windows portable ZIP with host Python\n", "      - name: Validate ZIP\n"),
    ("  build_windows:\n", "  build_win:\n"),
    ("\n", "\r\n"),
])
def test_overlay_fails_closed_when_upstream_moved(needle, repl):
    with pytest.raises(v.ValidationError):
        ov.apply(UPSTREAM.replace(needle, repl))


def test_overlay_fails_closed_on_ambiguity_and_foreign_cache_setup():
    with pytest.raises(v.ValidationError):  # the build type line a second time, in another job
        ov.apply(UPSTREAM + "        run: cmake \\\n            -DCMAKE_BUILD_TYPE=Release \\\n            -S .\n")
    with pytest.raises(v.ValidationError):  # upstream grew its own compiler cache: review before overlaying
        ov.apply(UPSTREAM.replace("            git\n", "            git\n            sccache\n"))
    with pytest.raises(v.ValidationError):  # a fourth step with the portable condition
        ov.apply(UPSTREAM.replace("      - name: Test native AMF lifecycle behavior\n",
                                  "      - name: Extra\n" + PORTABLE_IF + "        run: echo\n\n"
                                  "      - name: Test native AMF lifecycle behavior\n"))
    with pytest.raises(v.ValidationError):  # two different upload-artifact pins: nothing to reuse safely
        ov.apply(UPSTREAM.replace(f"        uses: {PIN}\n  build_windows", "        uses: actions/upload-artifact@"
                                  + "a" * 40 + "  # v9.9.9\n  build_windows"))
    with pytest.raises(v.ValidationError):
        ov.apply(UPSTREAM, "speed-0")


def test_overlay_steps_follow_the_workflow_rules():
    out = ov.apply(UPSTREAM)
    lines = out.split("\n")
    # a multiset difference: the lines the overlay added, however often the same text already was upstream
    added = collections.Counter(lines) - collections.Counter(UPSTREAM.split("\n"))
    uses = [ln.strip() for ln in added.elements() if ln.strip().startswith("uses:")]
    assert uses == [f"uses: {PIN}"]  # no new action, the pin is upstream's own
    # no ${{ }} inside a run: script (same rule test_workflows.py applies to the feed's workflows);
    # the overlay's own steps are the blocks whose name carries the marker
    steps = re.split(r"(?m)^(?=      - name: )", out)
    own = [s for s in steps if s.split("\n", 1)[0].endswith("(vp-overlay)")]
    assert len(own) == 3
    run_lines = 0
    for step in own:
        in_run, indent = False, 0
        for ln in step.split("\n"):
            stripped = ln.lstrip()
            cur = len(ln) - len(stripped)
            if in_run and stripped and cur <= indent:
                in_run = False
            if in_run:
                run_lines += 1
                assert "${{" not in ln, ln
            if re.match(r"run: [|>]", stripped):
                in_run, indent = True, cur
    assert run_lines > 10  # the check above really walked the overlay's scripts
    # the one upstream script the overlay edits (configure) gains no expression either
    assert not [ln for ln in added.elements() if "COMPILER_LAUNCHER" in ln and "${{" in ln]
    # the cache can only come from release builds of this repository, never from trial branches
    restore = out[out.index("      - name: Restore compiler cache (vp-overlay)"):out.index("      - name: Build Windows")]
    assert "status=success&event=push" in restore and "'^build/[0-9]+\\.[0-9]+\\.[0-9]+-n[0-9]+$'" in restore
    assert "head_repository.full_name" in restore and "ci-trial" not in restore
    assert "CCACHE_COMPILERCHECK=content" in restore and "CCACHE_BASEDIR" not in out
    for step in ("Restore compiler cache (vp-overlay)", "Pack compiler cache (vp-overlay)",
                 "Upload compiler cache (vp-overlay)"):
        block = out[out.index(f"      - name: {step}"):]
        block = block[:block.index("\n\n")]
        assert "        continue-on-error: true" in block.split("\n"), step  # cache trouble never fails a release
    assert "secrets." not in "\n".join(added) and "id-token" not in "\n".join(added)


def test_overlay_meta_block_is_strict():
    good = ov.describe(UPSTREAM)
    assert ov.check_meta(dict(good)) == good
    for bad in ({**good, "extra": 1}, {**good, "id": "speed-9"}, {**good, "result_sha256": "x"},
                {k: good[k] for k in ("id", "upstream_sha256")}, None, "speed-1"):
        with pytest.raises(v.ValidationError):
            ov.check_meta(bad)


def _repo_with_upstream(tmp_path, text=UPSTREAM):
    repo = tmp_path / "up"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "commit.gpgsign", "false")
    write(repo, "README.md", "hello\n")
    write(repo, ".github/workflows/ci.yml", "name: CI\non: push\njobs: {}\n")
    write(repo, ".github/workflows/ci-windows.yml", text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return repo, {"base": git(repo, "rev-parse", "HEAD").stdout.strip()}


def _meta(repo):
    with open(os.path.join(str(repo), ".vp-ci", "build-meta.json"), encoding="utf-8") as fh:
        return json.load(fh)


def test_assemble_applies_the_overlay_and_validate_rederives_it(tmp_path, monkeypatch):
    repo, world = _repo_with_upstream(tmp_path)
    ci = make_ci_dir(tmp_path)
    assert asb.assemble(assemble_args(world, ci, repo, ci_overlay="speed-1")) == 0
    meta = _meta(repo)
    wf = os.path.join(str(repo), ".github", "workflows", "ci-windows.yml")
    with open(wf, encoding="utf-8", newline="") as fh:
        present = fh.read()
    assert present == ov.apply(UPSTREAM) and "\r" not in present
    assert meta["ci_overlay"] == ov.describe(UPSTREAM) and meta["patch_commits"] == 0
    assert git(repo, "rev-list", "--count", f"{world['base']}..HEAD").stdout.strip() == "1"  # still one commit
    assert git(repo, "status", "--porcelain").stdout.strip() == ""

    monkeypatch.chdir(repo)
    base = world["base"]
    assert wp.check_ci_overlay(meta, base) == "speed-1"
    with pytest.raises(v.ValidationError):  # the recorded base is not the upstream file of this branch
        wp.check_ci_overlay({**meta, "ci_overlay": {**meta["ci_overlay"], "upstream_sha256": "0" * 64}}, base)
    with pytest.raises(v.ValidationError):  # an edited workflow with the overlay block dropped from the metadata
        wp.check_ci_overlay({k: val for k, val in meta.items() if k != "ci_overlay"}, base)
    with pytest.raises(v.ValidationError):  # the base is a commit id, never a ref expression
        wp.check_ci_overlay(meta, "HEAD~1")
    with open(wf, "a", encoding="utf-8", newline="\n") as fh:  # one extra step smuggled in after assembly
        fh.write("      - name: extra\n        run: echo extra\n")
    with pytest.raises(v.ValidationError):
        wp.check_ci_overlay(meta, base)
    with open(wf, "w", encoding="utf-8", newline="\n") as fh:  # overlay recorded, but the branch has the plain file
        fh.write(UPSTREAM)
    with pytest.raises(v.ValidationError):
        wp.check_ci_overlay(meta, base)


def test_validate_compares_with_the_upstream_commit_not_with_a_patch_commit(tmp_path, monkeypatch):
    # A build branch whose "patch" commit edited the workflow (assemble refuses to build one; this is a branch
    # made by hand).  The file at HEAD equals the file at HEAD~1, so a HEAD~1 baseline would wave it through.
    repo, world = _repo_with_upstream(tmp_path)
    wf = os.path.join(str(repo), ".github", "workflows", "ci-windows.yml")
    with open(wf, "a", encoding="utf-8", newline="\n") as fh:
        fh.write("      - name: smuggled\n        run: echo smuggled\n")
    git(repo, "commit", "-qam", "patch that edits the workflow")
    write(repo, ".vp-ci/build-meta.json", "{}\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "assemble")
    assert git(repo, "diff", "--quiet", "HEAD~1", "HEAD", "--", ".github", check=False).returncode == 0
    monkeypatch.chdir(repo)
    with pytest.raises(v.ValidationError):
        wp.check_ci_overlay({"patch_commits": 1}, world["base"])
    with open(wf, encoding="utf-8", newline="") as fh:
        tampered = fh.read()
    with pytest.raises(v.ValidationError):  # the same branch, claiming the overlay over its own tampered file
        wp.check_ci_overlay({"patch_commits": 1, "ci_overlay": {"id": "speed-1",
                                                                "upstream_sha256": ov.sha256_text(tampered),
                                                                "result_sha256": "0" * 64}}, world["base"])


def test_assemble_without_overlay_keeps_upstream_and_validate_accepts_only_that(tmp_path, monkeypatch):
    repo, world = _repo_with_upstream(tmp_path)
    ci = make_ci_dir(tmp_path)
    assert asb.assemble(assemble_args(world, ci, repo)) == 0  # no ci_overlay attribute at all: old callers
    meta = _meta(repo)
    assert "ci_overlay" not in meta
    monkeypatch.chdir(repo)
    assert wp.check_ci_overlay(meta, world["base"]) == "none"
    wf = os.path.join(str(repo), ".github", "workflows", "ci-windows.yml")
    with open(wf, "a", encoding="utf-8", newline="\n") as fh:
        fh.write("# edited\n")
    with pytest.raises(v.ValidationError):
        wp.check_ci_overlay(meta, world["base"])


def test_assemble_refuses_the_overlay_when_upstream_moved(tmp_path):
    repo, world = _repo_with_upstream(tmp_path, UPSTREAM.replace("      - name: Build Windows\n",
                                                                 "      - name: Compile\n"))
    ci = make_ci_dir(tmp_path)
    with pytest.raises(v.ValidationError):
        asb.assemble(assemble_args(world, ci, repo, ci_overlay="speed-1"))
    assert asb.main(["--repo", str(repo), "--ci-dir", str(ci), "--base", world["base"], "--tag", "2.20.0", "--n", "1",
                     "--branch", "build/2.20.0-n1", "--release-id", "200", "--published-at", "2026-11-22T06:38:51Z",
                     "--series-sha", "1" * 64, "--patch-count", "0", "--ci-overlay", "speed-1"]) == 1
