#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""The build script's keep-going mode and its failed action summary."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
SCRIPT = TOOLS / "aosp17_mondrian_build.sh"
ROOT = TOOLS.parent
SUMMARY = TOOLS / "summarize_build_errors.py"

# The two failed actions of a keep-going build, as soong_ui writes out/error.log.
ERROR_LOG = """\
FAILED: //external/gptfdisk:sgdisk clang++ sgdisk.cc
Outputs: out/soong/.intermediates/external/gptfdisk/sgdisk/android_arm64_armv8-5a_cortex-a76/obj/external/gptfdisk/sgdisk.o
Error: exited with code: 1
Command: /srv/.rbe/rewrapper --labels=type=compile,lang=cpp,compiler=clang """ + "-Wall " * 400 + """
Output:
external/gptfdisk/sgdisk.cc:134:16: error: 'main' should not be 'extern "C"' [-Werror,-Wmain]
  134 | extern "C" int main(int argc, char *argv[]) {
      |                ^
1 error generated.
FAILED: //packages/apps/Example:Example javac
Outputs: out/soong/.intermediates/packages/apps/Example/Example/android_common/javac/Example.jar
Error: exited with code: 1
Command: javac ...
Output:
packages/apps/Example/src/Example.java:10: error: cannot find symbol
1 error
"""


class SummarizeBuildErrorsTest(unittest.TestCase):
    def run_summary(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "error.log"
            log.write_text(text)
            p = subprocess.run([sys.executable, "-I", str(SUMMARY), str(log)], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_lists_every_failed_action_with_its_errors(self):
        out = self.run_summary(ERROR_LOG)
        self.assertIn("== 2 failed actions", out)
        self.assertIn("[1] //external/gptfdisk:sgdisk clang++ sgdisk.cc", out)
        self.assertIn("sgdisk.cc:134:16: error: 'main' should not be 'extern \"C\"'", out)
        self.assertIn("[2] //packages/apps/Example:Example javac", out)
        self.assertIn("Example.java:10: error: cannot find symbol", out)
        self.assertIn("output: out/soong/.intermediates/external/gptfdisk/sgdisk/", out)

    def test_leaves_out_command_lines_and_caret_lines(self):
        out = self.run_summary(ERROR_LOG)
        self.assertNotIn("rewrapper", out)
        self.assertNotIn("1 error generated", out)
        self.assertTrue(all(len(line) <= 320 for line in out.splitlines()))

    def test_colors_are_removed(self):
        out = self.run_summary("FAILED: //a:b clang++ x.cc\nError: exited with code: 1\nOutput:\n"
                               "\x1b[1mx.cc:1:2: \x1b[0m\x1b[0;1;31merror: \x1b[0m\x1b[1mbad\x1b[0m\n")
        self.assertIn("| x.cc:1:2: error: bad", out)
        self.assertNotIn("\x1b", out)

    def test_output_without_error_lines_shows_its_end(self):
        out = self.run_summary("FAILED: //a:b genrule\nError: exited with code: 2\nOutput:\nfirst\nlast words\n")
        self.assertIn("| last words", out)


class BuildProfileTest(unittest.TestCase):
    def test_build_profile_passes_the_check_of_the_build_workflow(self):
        # The workflow runs this check before syncing; a project the build
        # profile adds without a review entry fails the build at once.
        p = subprocess.run([sys.executable, "-I", str(TOOLS / "check_mondrian_build_profile.py")],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)


class BuildScriptTest(unittest.TestCase):
    def test_keep_going_is_the_default_for_building_stages(self):
        script = SCRIPT.read_text()
        self.assertIn('KEEP_GOING="${KEEP_GOING:-true}"', script)
        self.assertIn('if [[ "$KEEP_GOING" == true ]]; then make_args=(-k); fi', script)
        for target in ("vendorimage", "bacon", "recoveryimage"):
            self.assertRegex(script, rf'm "\$\{{make_args\[@\]\}}" {target} 2>&1')
        # The analysis stage has nothing to keep going for.
        self.assertIn("graph)  m nothing 2>&1", script)

    def test_package_is_the_one_the_build_printed(self):
        script = SCRIPT.read_text()
        self.assertIn("sed -n 's/^PE package: //p' \"$LOGS/build.log\"", script)
        self.assertNotIn('$(get_build_var PRODUCT_OUT)/$pe_version.zip', script)
        for item in ("Package=", "Path=", "Size=", "SHA-256="):
            self.assertIn(f'"{item}', script)

    def test_failed_actions_are_summarized(self):
        script = SCRIPT.read_text()
        self.assertIn('python3 "$SCRIPT_DIR/summarize_build_errors.py" out/error.log', script)
        self.assertTrue(SUMMARY.is_file())

    def test_server_build_environment_is_kept(self):
        # ServerHive terminates a build without its RBE/ninja environment.
        script = SCRIPT.read_text()
        self.assertNotRegex(script, r"(?m)^\s*(unset|export)\s+(USE_RBE|SOONG_NINJA|CUSTOM_NINJA_BIN|BASH_ENV)\b")
        self.assertNotRegex(script, r"(?m)^\s*(USE_RBE|SOONG_NINJA|CUSTOM_NINJA_BIN|BASH_ENV)=")

    def test_google_apps_are_extracted_before_lunch(self):
        # The product configuration installs the Google apps (and their
        # framework defaults) only once they are all there; a failed
        # extraction stops the build (set -o pipefail) instead of leaving the
        # AOSP apps in place without a word.
        script = SCRIPT.read_text()
        self.assertIn("set -euo pipefail", script)
        step = script.index("python3 vendor/aosp/googleapps/extract_google_apps.py "
                            "--cache \"$TREE/.cache/googleapps\" 2>&1")
        self.assertIn('| tee "$LOGS/googleapps.log"', script[step:step + 200])
        self.assertLess(script.index("repo forall -j\"$jobs\" -c \"bash '$SCRIPT_DIR/restore_worktree.sh'\""), step)
        self.assertLess(step, script.index("source build/envsetup.sh"))
        self.assertLess(step, script.index('lunch "$target"'))

    def test_release_version_is_checked_and_passed_to_the_build(self):
        # The version input of the build becomes CUSTOM_RELEASE_VERSION of
        # vendor/aosp, which Settings shows as v1.0; empty keeps its default.
        script = SCRIPT.read_text()
        start = script.index('[[ -z "$PE_RELEASE" ||')
        check = script[start:script.index("exit 2; }", start) + len("exit 2; }")]
        self.assertLess(start, script.index("# Host prerequisites"))

        def run(value):
            return subprocess.run(["bash", "-c", f'set -eu; PE_RELEASE="$1"\n{check}\necho ok',
                                   "bash", value], capture_output=True, text=True)

        for value in ("", "1.0", "1.1", "1.5", "1.0.1", "10.15"):
            p = run(value)
            self.assertEqual((p.returncode, p.stdout), (0, "ok\n"), repr(value))
        for value in ("1", "1.0 beta", "v1.0", "1.0-rc1", "1,0", "1.0.1.2", "1.0\n", "$(id)"):
            p = run(value)
            self.assertEqual(p.returncode, 2, repr(value))
            self.assertIn("::error::invalid version", p.stdout)

        export = script.index('    export CUSTOM_RELEASE_VERSION="$PE_RELEASE"\nelse\n'
                              '    unset CUSTOM_RELEASE_VERSION\nfi\n')
        self.assertLess(export, script.index("source build/envsetup.sh"))
        self.assertIn('"Release=$(get_build_var CUSTOM_RELEASE_VERSION)"', script)

    def test_every_build_has_its_own_build_number(self):
        # The build number is in the build fingerprint: with Soong's default
        # (eng.<user>) every build of the server had the same one, and a build
        # flashed over the previous one kept the parsed manifests of its old
        # system apps (a Settings tile labelled with another string).
        script = SCRIPT.read_text()
        line = 'export BUILD_NUMBER="${BUILD_NUMBER:-$(date -u +%Y%m%d.%H%M%S)}"'
        self.assertLess(script.index(line), script.index("source build/envsetup.sh"))
        self.assertIn('"Build number=$BUILD_NUMBER"', script)

        def run(env):
            return subprocess.run(["bash", "-c", f"set -eu\n{line}\necho \"$BUILD_NUMBER\""],
                                  capture_output=True, text=True, env=env)

        p = run({"PATH": "/usr/bin:/bin"})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertRegex(p.stdout, r"^\d{8}\.\d{6}\n$")
        p = run({"PATH": "/usr/bin:/bin", "BUILD_NUMBER": "12345678"})
        self.assertEqual(p.stdout, "12345678\n")

    def test_script_is_valid_bash(self):
        p = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)


class CameraAppPinTest(unittest.TestCase):
    """The camera app is MIUI Camera 5.3 of the cupid OTA, patched at build time."""

    def test_build_script_reproduces_the_cupid_camera(self):
        text = SCRIPT.read_text()
        self.assertIn("--source device/xiaomi/mondrian/miuicamera/ota-source.json", text)
        self.assertIn("--list device/xiaomi/mondrian/miuicamera/proprietary-files.txt"
                      "=vendor/xiaomi/mondrian/miuicamera", text)
        # After the stock extraction, which owns vendor/xiaomi/mondrian/proprietary.
        self.assertLess(text.index('tee "$LOGS/proprietary.log"'), text.index('tee "$LOGS/miuicamera.log"'))

    def test_build_script_reproduces_the_stock_face_engine(self):
        text = SCRIPT.read_text()
        # The stock OTA, without its default firmware and kernel lists (--source).
        self.assertIn("--source device/xiaomi/sm8450-common/proprietary/ota-source.json \\\n"
                      "    --list device/xiaomi/mondrian/miuiface/proprietary-files.txt"
                      "=vendor/xiaomi/mondrian/miuiface", text)
        # After the stock extraction, whose cached product image it reuses.
        self.assertLess(text.index('tee "$LOGS/proprietary.log"'), text.index('tee "$LOGS/miuiface.log"'))

    def test_smali_tools_are_synced(self):
        import xml.etree.ElementTree as ET
        root = ET.parse(TOOLS.parent / "aosp17_pe_bootstrap.xml").getroot()
        project = next(e for e in root.iter("project") if e.get("path") == "external/google-smali")
        self.assertNotIn("notdefault", (project.get("groups") or "").split(","))
        for name in ("aosp17_pe_mondrian_build.xml", "aosp17_pe_mondrian_source_audit.xml"):
            removed = {e.get("name") for e in ET.parse(TOOLS.parent / name).getroot().iter("remove-project")}
            self.assertNotIn("platform/external/google-smali", removed)

    def test_no_stock_camera_framework_redirects(self):
        import xml.etree.ElementTree as ET
        root = ET.parse(TOOLS.parent / "aosp17_pe_mondrian_build.xml").getroot()
        project = next(e for e in root.iter("project") if e.get("path") == "frameworks/base")
        # The REVIEW and CTA redirects of the stock camera (0f0b649d, 78bc4c1e) are not in the build:
        # 3c26661e is e7b066c8 plus the A18-style UI work (hearing card, home time, status bar,
        # pause point, rules, colour notification icons, media card third row), none of which
        # carries them; 9232bfa5 adds to it the media pills, one player at a time, the
        # vibratorfeature connection and session actions for older media apps; e9f07afb lets
        # the native vibrator providers find vibratorfeature too; 581de156 adds pocket mode and
        # the face down detection switch; d6f7545a restarts background apps when the screen
        # resolution changes.
        self.assertEqual(project.get("revision"), "c85365972aba23fd52e1166440baf9a36d0dda61")

    def test_no_camera_app_source_project(self):
        import xml.etree.ElementTree as ET
        root = ET.parse(TOOLS.parent / "aosp17_pe_mondrian_build.xml").getroot()
        paths = {e.get("path") for e in root.iter("project")}
        self.assertNotIn("packages/apps/Aperture", paths)
        self.assertIn("vendor/xiaomi/mondrian", paths)

    def test_boot_control_is_an_organization_commit_of_a_port_branch(self):
        import xml.etree.ElementTree as ET
        root = ET.parse(TOOLS.parent / "aosp17_pe_mondrian_build.xml").getroot()
        project = next(e for e in root.iter("project") if e.get("path") == "hardware/qcom-caf/bootctrl")
        self.assertEqual(project.get("name"), "hardware_qcom-caf_bootctrl")
        self.assertEqual(project.get("remote"), "reborn-mondrian")
        self.assertRegex(project.get("revision"), r"^[0-9a-f]{40}$")
        self.assertRegex(project.get("upstream"), r"^refs/heads/port/a17-bootctrl-lineage-24\.0-caf-")

    def test_qualcomm_telephony_is_the_unchanged_qssi17_import(self):
        import xml.etree.ElementTree as ET
        root = ET.parse(TOOLS.parent / "aosp17_pe_mondrian_build.xml").getroot()
        project = next(e for e in root.iter("project") if e.get("path") == "vendor/codeaurora/telephony")
        self.assertEqual(project.get("name"), "vendor_codeaurora_telephony")
        self.assertEqual(project.get("remote"), "reborn-mondrian")
        # The two-parent import whose tree is exactly Qualcomm's LA.QSSI.17.0.r1-12400-qssi.0.
        self.assertEqual(project.get("revision"), "58543d6299a7c99eac59eda56774372bd3c4e618")
        self.assertRegex(project.get("upstream"), r"^refs/heads/port/a17-qti-telephony-qssi17-")

    def test_hardware_xiaomi_is_the_telephony_stub_branch(self):
        import xml.etree.ElementTree as ET
        root = ET.parse(TOOLS.parent / "aosp17_pe_mondrian_build.xml").getroot()
        project = next(e for e in root.iter("project") if e.get("path") == "hardware/xiaomi")
        self.assertEqual(project.get("name"), "android_hardware_xiaomi")
        self.assertEqual(project.get("remote"), "reborn-mondrian")
        self.assertRegex(project.get("revision"), r"^[0-9a-f]{40}$")
        self.assertRegex(project.get("upstream"), r"^refs/heads/port/a17-xiaomi-telephony-stub-")

    def test_qualcomm_power_is_the_adpf_branch(self):
        import xml.etree.ElementTree as ET
        root = ET.parse(TOOLS.parent / "aosp17_pe_mondrian_build.xml").getroot()
        project = next(e for e in root.iter("project") if e.get("path") == "vendor/qcom/opensource/power")
        self.assertEqual(project.get("name"), "vendor_qcom_opensource_power")
        self.assertEqual(project.get("remote"), "reborn-mondrian")
        self.assertRegex(project.get("revision"), r"^[0-9a-f]{40}$")
        self.assertRegex(project.get("upstream"), r"^refs/heads/port/a17-power-aidl-v4-adpf-")

    def test_qualcomm_vibrator_is_the_mondrian_review_branch(self):
        import xml.etree.ElementTree as ET
        root = ET.parse(TOOLS.parent / "aosp17_pe_mondrian_build.xml").getroot()
        project = next(e for e in root.iter("project") if e.get("path") == "vendor/qcom/opensource/vibrator")
        self.assertEqual(project.get("name"), "vendor_qcom_opensource_vibrator")
        self.assertRegex(project.get("revision"), r"^[0-9a-f]{40}$")
        self.assertRegex(project.get("upstream"), r"^refs/heads/port/a17-mondrian-vibrator-")

    def test_qualcomm_sepolicy_is_at_the_paths_sm8450_common_includes(self):
        # BoardConfigCommon.mk includes device/qcom/sepolicy_vndr/sm8450/SEPolicy.mk, which
        # sets QSSI_SEPOLICY_PATH := device/qcom/sepolicy: both paths are fixed.
        import xml.etree.ElementTree as ET
        root = ET.parse(TOOLS.parent / "aosp17_pe_mondrian_build.xml").getroot()
        for path, name in (("device/qcom/sepolicy_vndr/sm8450", "device_qcom_sepolicy_vndr_sm8450"),
                           ("device/qcom/sepolicy", "device_qcom_sepolicy")):
            with self.subTest(path=path):
                project = next(e for e in root.iter("project") if e.get("path") == path)
                self.assertEqual(project.get("name"), name)
                self.assertEqual(project.get("remote"), "reborn-mondrian")
                self.assertRegex(project.get("revision"), r"^[0-9a-f]{40}$")
                self.assertRegex(project.get("upstream"), r"^refs/heads/port/a17-mondrian-sepolicy-")


class WorktreeRestoreTest(unittest.TestCase):
    """Missing files come back; the build server's own changes stay."""

    RESTORE = TOOLS / "restore_worktree.sh"
    NAME = "external/google-cloud-java"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "google-cloud-java"
        self.bp = self.project / "java-kms" / "google-cloud-kms" / "Android.bp"
        self.bp.parent.mkdir(parents=True)
        self.bp.write_text('java_library_host { name: "google-cloud-kms" }\n')
        self.config = self.project / "config.go"
        self.config.write_text("func NinjaBin() string {\n")
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.project, check=True, capture_output=True)

    def restore(self):
        env = {"PATH": "/usr/bin:/bin", "HOME": self.tmp.name, "REPO_PATH": self.NAME}
        p = subprocess.run(["bash", str(self.RESTORE)], cwd=self.project, env=env,
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_missing_files_are_restored_and_server_changes_kept(self):
        self.bp.unlink()
        patched = "func NinjaBin() string {/* SRA custom ninja begin */\n"
        self.config.write_text(patched)
        (self.project / "extracted.so").write_bytes(b"\x7fELF")
        self.assertEqual(self.restore(), f"restored: {self.NAME} (1 missing files)\n")
        self.assertIn("google-cloud-kms", self.bp.read_text())
        self.assertEqual(self.config.read_text(), patched)
        self.assertTrue((self.project / "extracted.so").exists())

    def test_changed_files_alone_are_left_as_they_are(self):
        self.config.write_text("func NinjaBin() string {/* SRA */\n")
        self.assertEqual(self.restore(), "")
        self.assertIn("SRA", self.config.read_text())

    def test_checkout_cut_short_is_put_back_to_head(self):
        self.bp.unlink()
        self.config.write_text("partly written")
        (self.project / ".git" / "index.lock").write_text("")
        self.assertEqual(self.restore(), f"restored: {self.NAME} (interrupted checkout)\n")
        self.assertTrue(self.bp.exists())
        self.assertEqual(self.config.read_text(), "func NinjaBin() string {\n")
        self.assertFalse((self.project / ".git" / "index.lock").exists())

    def test_first_checkout_cut_short_without_index_is_put_back(self):
        self.bp.unlink()
        (self.project / ".git" / "index").unlink()
        self.assertEqual(self.restore(), f"restored: {self.NAME} (interrupted checkout)\n")
        self.assertTrue(self.bp.exists())

    def test_complete_tree_is_left_alone(self):
        self.assertEqual(self.restore(), "")

    def test_many_missing_files_go_through_stdin(self):
        many = self.project / "many"
        many.mkdir()
        for i in range(3000):
            (many / f"{'f' * 200}{i}").write_text("x")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "many")
        for f in many.iterdir():
            f.unlink()
        self.assertEqual(self.restore(), f"restored: {self.NAME} (3000 missing files)\n")
        self.assertEqual(len(list(many.iterdir())), 3000)

    def test_build_script_checks_every_project_after_repo_sync(self):
        script = SCRIPT.read_text()
        check = script.index("repo forall -j\"$jobs\" -c \"bash '$SCRIPT_DIR/restore_worktree.sh'\"")
        self.assertLess(script.index("repo sync -c"), check)
        self.assertLess(check, script.index("git -C vendor/gapps lfs pull"))
        self.assertLess(check, script.index("extract_proprietary.py"))


class ServerNinjaTest(unittest.TestCase):
    """A build that would go around the server's ninja does not start."""

    def test_build_stops_before_lunch_without_the_server_ninja_patch(self):
        script = SCRIPT.read_text()
        guard = script.index("! grep -q 'CUSTOM_NINJA_BIN' build/soong/ui/build/config.go")
        self.assertIn('if [[ -n "${CUSTOM_NINJA_BIN:-}" ]]', script[guard - 60:guard])
        self.assertLess(guard, script.index("source build/envsetup.sh"))
        self.assertNotIn("git reset -q --hard HEAD\n    echo \"restored: $name\"\n",
                         (TOOLS / "restore_worktree.sh").read_text())

    def snippet(self):
        script = SCRIPT.read_text()
        start = script.index("    if git -C build/soong rev-parse --git-dir")
        end = script.index("\n    fi\n", start) + len("\n    fi\n")
        self.assertLess(end, script.index("repo sync -c"))
        return script[start:end]

    def test_server_patch_of_config_go_does_not_stop_the_checkout(self):
        # build/soong of the manifest reads CUSTOM_NINJA_BIN itself; the server's
        # patch of config.go in a checkout is given back to its commit before
        # repo sync, and nothing else of the checkout is touched.
        with tempfile.TemporaryDirectory() as td:
            soong = Path(td) / "build" / "soong"
            config = soong / "ui" / "build" / "config.go"
            config.parent.mkdir(parents=True)
            committed = "func NinjaBin() string {\n\tif bin, ok := c.environ.Get(\"CUSTOM_NINJA_BIN\")\n"
            config.write_text(committed)
            other = soong / "other.go"
            other.write_text("package other\n")
            git = lambda *a: subprocess.run(["git", *a], cwd=soong, check=True, capture_output=True)
            git("init", "-q")
            git("add", "-A")
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c")
            config.write_text("func NinjaBin() string {/* SRA custom ninja begin */\n")
            other.write_text("package other // local\n")
            p = subprocess.run(["bash", "-c", "set -euo pipefail\n" + self.snippet()], cwd=td,
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("given back to its commit", p.stdout)
            self.assertEqual(config.read_text(), committed)
            self.assertEqual(other.read_text(), "package other // local\n")
            # A clean checkout, or none at all, is left alone.
            p = subprocess.run(["bash", "-c", "set -euo pipefail\n" + self.snippet()], cwd=td,
                               capture_output=True, text=True)
            self.assertEqual((p.returncode, p.stdout), (0, ""), p.stderr)
        with tempfile.TemporaryDirectory() as td:
            p = subprocess.run(["bash", "-c", "set -euo pipefail\n" + self.snippet()], cwd=td,
                               capture_output=True, text=True)
            self.assertEqual((p.returncode, p.stdout), (0, ""), p.stderr)

    def test_build_soong_of_the_manifest_runs_the_server_ninja(self):
        # The pin of build/soong is the commit whose NinjaBin() reads CUSTOM_NINJA_BIN.
        bootstrap = (ROOT / "aosp17_pe_bootstrap.xml").read_text()
        self.assertIn('path="build/soong" name="build_soong" remote="reborn" '
                      'revision="c34e360c6ed24e0f6b594a5b70c38591ccd64b28"', bootstrap)


if __name__ == "__main__":
    unittest.main()
