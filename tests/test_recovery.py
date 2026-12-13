#!/usr/bin/env python3
"""
Automated tests for MT7925/MT7922 Bluetooth recovery driver (issues #2, #3, #4, #5, and #6).

Validates:
1. C retry logic compiles and runs all test cases (verifying that repeated firmware
   download failures and WMT timeouts reset at most MAX times, then stop, and successful
   setup re-arms). Firmware-download retries follow fw_dl_retry_count, including
   non-default values inside the documented bounds.
2. Source-level checks on btmtk.c and btmtk.h to verify that:
   - BTMTK_FW_DL_RETRY_DEFAULT/MIN/MAX and BTMTK_WMT_MAX_RETRIES are defined in btmtk.h.
   - fw_dl_retry_count is a module parameter with those bounds, documented for modinfo.
   - fw_dl_retries and wmt_retries counters live in the module-private
     struct btmtk_retry_state, not in struct btmtk_data (which stock btusb
     allocates with its own sizeof()).
   - Firmware download failure path bounds reset attempts by fw_dl_retry_count.
   - WMT func-ctrl timeout path bounds reset attempts by BTMTK_WMT_MAX_RETRIES.
   - Counters are incremented only when a reset is requested.
   - Clear log messages are issued when retry limits are reached.
   - Setup completion resets both retry counters to 0 (re-arming recovery).
   - Old single-bit test_and_set_bit retry spending is eliminated.
   - <linux/unaligned.h> include is guarded with LINUX_VERSION_CODE for pre-6.12 kernels.
   - Preprocessor stub test proves asm/unaligned.h is selected for <6.12 and linux/unaligned.h for >=6.12.
   - kmalloc_obj is guarded for pre-7.0 kernels.
   - Compile-time #error guard enforces Linux 6.4+ floor (devcoredump API).
   - dkms.conf BUILD_EXCLUSIVE_KERNEL regex matches 6.4+ and rejects older kernels.
3. Python behavioral simulation modeling bounded counters and re-arm logic for both
   firmware download failures and WMT func-ctrl timeouts.
4. Clean compilation against installed kernel headers (and older [6.4, 6.12) kernels if present)
   without loading modules or touching the host's Bluetooth system.
"""

import gzip
import lzma
import os
import re
import subprocess
import tempfile
import textwrap
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# Contract for the fw_dl_retry_count module parameter (issue #5).
FW_DL_RETRY_DEFAULT = 3
FW_DL_RETRY_MIN = 0
FW_DL_RETRY_MAX = 10
FW_DL_RETRY_PARM_DESC = (
    "Firmware download reset retries for MT7922 and MT7925 "
    "(default 3, range 0-10)"
)


def set_fw_dl_retry_count(current, text):
    """Host model of param_set_uint_minmax for fw_dl_retry_count.

    Matches kstrtouint base 0, including one trailing newline, and leaves
    current unchanged when the text is not an in-range unsigned integer.
    """
    if not isinstance(text, str):
        return current
    parsed = text[:-1] if text.endswith("\n") else text
    if not re.fullmatch(r"(0x[0-9A-Fa-f]+|0[0-7]*|[1-9][0-9]*)", parsed):
        return current
    value = int(parsed, 0)
    if value > 0xFFFFFFFF or value < FW_DL_RETRY_MIN or value > FW_DL_RETRY_MAX:
        return current
    return value


class TestSourceIntegrity(unittest.TestCase):
    """Verifies btmtk.c and btmtk.h source implementation matches bounded recovery requirements."""

    @classmethod
    def setUpClass(cls):
        btmtk_c_path = os.path.join(REPO_ROOT, "btmtk.c")
        with open(btmtk_c_path, "r", encoding="utf-8") as f:
            cls.btmtk_c = f.read()

        btmtk_h_path = os.path.join(REPO_ROOT, "btmtk.h")
        with open(btmtk_h_path, "r", encoding="utf-8") as f:
            cls.btmtk_h = f.read()

        dkms_conf_path = os.path.join(REPO_ROOT, "dkms.conf")
        with open(dkms_conf_path, "r", encoding="utf-8") as f:
            cls.dkms_conf = f.read()

        readme_path = os.path.join(REPO_ROOT, "README.md")
        with open(readme_path, "r", encoding="utf-8") as f:
            cls.readme = f.read()

    def test_ci_runs_tests_on_every_pull_request(self):
        """The workflow must run `make test` for every PR and for pushes to main."""
        path = os.path.join(REPO_ROOT, ".github", "workflows", "ci.yml")
        with open(path, "r", encoding="utf-8") as f:
            workflow = f.read()

        triggers = workflow.split("\njobs:", 1)[0]
        self.assertRegex(
            triggers, r"(?m)^  pull_request:\s*$",
            "CI must trigger on every pull request, with no branch or path filter",
        )
        self.assertRegex(
            triggers, r"(?m)^  push:\n    branches: \[main\]$",
            "CI must also run on pushes to main",
        )
        self.assertNotIn("schedule:", triggers)
        self.assertRegex(workflow, r"(?m)^\s+run: make test$")
        self.assertRegex(
            workflow, r'(?m)^\s+echo "KDIR=\$kdir" >> "\$GITHUB_ENV"$',
            "CI must pin the kernel build tree instead of using the runner's own kernel",
        )
        self.assertNotIn("continue-on-error", workflow)

    def _workflow(self):
        path = os.path.join(REPO_ROOT, ".github", "workflows", "ci.yml")
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    def _matrix_kernels(self):
        entries = re.findall(
            r"(?m)^          - kernel: (\d+)\.(\d+)\.(\d+)\n            sha256: ([0-9a-f]{64})$",
            self._workflow(),
        )
        return [(int(a), int(b), int(c), sha) for a, b, c, sha in entries]

    def test_ci_builds_against_a_kernel_on_each_side_of_every_version_gate(self):
        """The kernel matrix must compile both branches of each LINUX_VERSION_CODE gate."""
        workflow = self._workflow()
        self.assertRegex(
            workflow,
            r'(?m)^\s+run: scripts/build-against-kernel\.sh "\$KERNEL_VERSION" "\$KERNEL_SHA256"$',
        )
        kernels = [k[:2] for k in self._matrix_kernels()]
        self.assertEqual(len(kernels), len(set(kernels)), "one matrix entry per kernel series")

        # Every gate in btmtk.c, so a new gate cannot be added without a
        # matrix entry that exercises it.
        gates = sorted(
            {
                (int(a), int(b))
                for a, b in re.findall(
                    r"LINUX_VERSION_CODE\s*(?:>=|<)\s*KERNEL_VERSION\(\s*(\d+)\s*,\s*(\d+)\s*,\s*0\s*\)",
                    self.btmtk_c,
                )
            }
        )
        self.assertEqual(gates, [(6, 4), (6, 12), (7, 0)])
        floor = gates[0]
        self.assertIn(floor, kernels, "the matrix must build the oldest supported series")
        self.assertEqual(min(kernels), floor, "the matrix must not claim kernels below the floor")
        for gate in gates[1:]:
            self.assertIn(gate, kernels, f"the matrix must build the first series at gate {gate}")
            self.assertTrue(
                any(floor <= k < gate for k in kernels),
                f"the matrix must build a series below gate {gate}",
            )
        # The last series before the unaligned.h move is the closest check of
        # the fallback include.
        self.assertIn((6, 11), kernels)

    def test_kernel_matrix_builds_with_and_without_dev_coredump(self):
        """Distribution kernels set CONFIG_DEV_COREDUMP and defconfig does not; both must build."""
        path = os.path.join(REPO_ROOT, "scripts", "build-against-kernel.sh")
        with open(path, "r", encoding="utf-8") as f:
            script = f.read()
        calls = re.findall(r"(?m)^\s*build_module ([yn])$", script)
        self.assertEqual(calls, ["n", "y"])
        # The second build must fail rather than silently repeat the first.
        self.assertIn('error: could not enable CONFIG_DEV_COREDUMP', script)
        self.assertLess(
            script.index("could not enable CONFIG_DEV_COREDUMP"),
            script.rindex("build_module y"),
        )

    def test_readme_lists_the_kernels_ci_builds(self):
        match = re.search(r"^## Requirements\n(.*?)(?=^## )", self.readme, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match, "README must have a Requirements section")
        sentence = re.search(r"builds the module\s+against Linux ([^\n]*(?:\n[^\n]+)*?)\. ", match.group(1))
        self.assertIsNotNone(sentence, "README must say which kernels CI builds against")
        listed = re.findall(r"(\d+)\.(\d+)", sentence.group(1))
        self.assertEqual(
            [(int(a), int(b)) for a, b in listed],
            sorted(k[:2] for k in self._matrix_kernels()),
            "README kernel list must match the CI matrix",
        )

    def test_ci_checks_release_consistency_on_tags(self):
        workflow = self._workflow()
        triggers = workflow.split("\njobs:", 1)[0]
        self.assertRegex(triggers, r"(?m)^    tags: \['v\*'\]$", "CI must run on release tags")
        self.assertIn(
            "RELEASE_TAG: ${{ github.ref_type == 'tag' && github.ref_name || '' }}", workflow
        )
        self.assertRegex(
            workflow,
            r'(?m)^\s+run: scripts/check-release-consistency\.sh \$\{RELEASE_TAG:\+"\$RELEASE_TAG"\}$',
        )

    def test_release_version_agrees_everywhere(self):
        """dkms.conf, the module VERSION string, and every README path must name one version."""
        dkms = re.findall(r'^PACKAGE_VERSION="([^"]+)"$', self.dkms_conf, re.MULTILINE)
        self.assertEqual(len(dkms), 1, "dkms.conf must set PACKAGE_VERSION exactly once")
        version = dkms[0]
        self.assertRegex(version, r"^\d+\.\d+\.\d+$", "PACKAGE_VERSION must be MAJOR.MINOR.PATCH")

        module = re.findall(r'^#define\s+VERSION\s+"([^"]+)"$', self.btmtk_c, re.MULTILINE)
        self.assertEqual(module, [version], "btmtk.c VERSION must match dkms.conf PACKAGE_VERSION")
        self.assertIn("MODULE_VERSION(VERSION);", self.btmtk_c)

        # DKMS keys an install by name and version, so a stale README path or -v
        # argument installs the wrong tree or fails outright.
        readme_versions = re.findall(
            r"(?:/usr/src/mt7925-bt-recovery-|-m mt7925-bt-recovery -v )(\d+(?:\.\d+)*)",
            self.readme,
        )
        self.assertGreaterEqual(len(readme_versions), 5, "README install steps must name the version")
        self.assertEqual(
            set(readme_versions),
            {version},
            "every README source path and dkms -v argument must match dkms.conf PACKAGE_VERSION",
        )

    def test_readme_documents_upgrade_from_older_version(self):
        """An existing install must be removed before the current version is added."""
        version = re.search(r'^PACKAGE_VERSION="([^"]+)"$', self.dkms_conf, re.MULTILINE).group(1)
        match = re.search(r"^## Upgrade from [^\n]*\n(.*?)(?=^## |\Z)", self.readme, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match, "README must have an upgrade section")
        section = match.group(1)

        # The old version is a shell variable so the section never pins a stale
        # version in a path that test_release_version_agrees_everywhere checks.
        remove = 'sudo dkms remove -m mt7925-bt-recovery -v "$OLD" --all'
        steps = [
            "OLD=0.2.0",
            remove,
            'sudo rm -rf "/usr/src/mt7925-bt-recovery-$OLD"',
            "git pull",
            f"sudo install -d /usr/src/mt7925-bt-recovery-{version}",
            f"sudo dkms add -m mt7925-bt-recovery -v {version}",
            f"sudo dkms install -m mt7925-bt-recovery -v {version}",
            "cat /sys/module/btmtk/version",
        ]
        positions = []
        for step in steps:
            self.assertIn(step, section, f"upgrade section must contain: {step}")
            positions.append(section.index(step))
        self.assertEqual(positions, sorted(positions), "upgrade steps must appear in order")

    def test_fw_dl_retry_bounds_defined_in_header(self):
        """Ensure firmware-download retry default and bounds are defined in btmtk.h."""
        expected = {
            "BTMTK_FW_DL_RETRY_DEFAULT": FW_DL_RETRY_DEFAULT,
            "BTMTK_FW_DL_RETRY_MIN": FW_DL_RETRY_MIN,
            "BTMTK_FW_DL_RETRY_MAX": FW_DL_RETRY_MAX,
        }
        for name, value in expected.items():
            with self.subTest(name=name):
                match = re.search(rf"#define\s+{name}\s+(\d+)", self.btmtk_h)
                self.assertIsNotNone(match, f"{name} must be defined in btmtk.h")
                self.assertEqual(int(match.group(1)), value)
        self.assertNotIn(
            "BTMTK_FW_DL_MAX_RETRIES",
            self.btmtk_h,
            "Fixed BTMTK_FW_DL_MAX_RETRIES cap must be replaced by the module parameter bounds",
        )

    def test_wmt_max_retries_defined_in_header(self):
        """Ensure BTMTK_WMT_MAX_RETRIES is defined as a bounded integer in btmtk.h."""
        match = re.search(r"#define\s+BTMTK_WMT_MAX_RETRIES\s+(\d+)", self.btmtk_h)
        self.assertIsNotNone(match, "BTMTK_WMT_MAX_RETRIES must be defined in btmtk.h")
        self.assertEqual(int(match.group(1)), 3, "BTMTK_WMT_MAX_RETRIES should be 3")

    def test_btmtk_data_not_extended(self):
        """Ensure struct btmtk_data carries no module-private fields.

        Stock btusb allocates struct btmtk_data as hci_dev private data using
        the in-tree sizeof(). A field added here would be read and written past
        the end of that allocation, so the struct must end where upstream's does.
        """
        struct_match = re.search(
            r"struct\s+btmtk_data\s*\{(.*?)\n\};", self.btmtk_h, re.DOTALL
        )
        self.assertIsNotNone(struct_match, "struct btmtk_data definition should exist in btmtk.h")
        struct_body = re.sub(r"/\*.*?\*/", "", struct_match.group(1), flags=re.DOTALL)
        for counter in ("fw_dl_retries", "wmt_retries"):
            self.assertNotIn(
                counter,
                struct_body,
                f"{counter} must not be a field of struct btmtk_data (stock btusb sizes it)",
            )
        fields = [line.strip() for line in struct_body.splitlines() if line.strip()]
        self.assertEqual(
            fields[-1],
            "spinlock_t isorxlock;",
            "struct btmtk_data must end with upstream's last field, isorxlock",
        )

    def test_counters_in_private_retry_state(self):
        """Ensure both retry counters are fields of btmtk.c's struct btmtk_retry_state."""
        struct_match = re.search(
            r"struct\s+btmtk_retry_state\s*\{([^}]+)\};", self.btmtk_c, re.DOTALL
        )
        self.assertIsNotNone(
            struct_match, "struct btmtk_retry_state definition should exist in btmtk.c"
        )
        struct_body = struct_match.group(1)
        for counter in ("fw_dl_retries", "wmt_retries"):
            self.assertRegex(
                struct_body,
                rf"u32\s+{counter}\s*;",
                f"{counter} must be a u32 field of struct btmtk_retry_state",
            )
        self.assertNotIn(
            "btmtk_retry_state",
            self.btmtk_h,
            "struct btmtk_retry_state is module-private and must stay out of btmtk.h",
        )

    def test_retry_state_is_interface_devres(self):
        """Ensure the retry state is a devres on the USB interface, found before allocating."""
        func_match = re.search(
            r"btmtk_retry_state_get\s*\(\s*struct\s+btmtk_data\s*\*\s*data\s*\)\s*\{(.*?)\n\}",
            self.btmtk_c,
            re.DOTALL,
        )
        self.assertIsNotNone(func_match, "btmtk_retry_state_get() should exist in btmtk.c")
        body = func_match.group(1)
        self.assertRegex(body, r"&\s*data->intf->dev", "retry state must hang off the USB interface")
        find = body.find("devres_find")
        alloc = body.find("devres_alloc")
        add = body.find("devres_add")
        self.assertTrue(
            -1 < find < alloc < add,
            "btmtk_retry_state_get() must reuse an existing devres before allocating a new one",
        )

    def test_retry_state_fetched_for_recovery_chips(self):
        """Ensure setup fetches the retry state in the MT7922/MT7925 case and fails on -ENOMEM."""
        pattern = re.compile(
            r"case\s+0x7922\s*:\s*case\s+0x7925\s*:(?:(?!case\s+0x7961).)*?"
            r"retry\s*=\s*btmtk_retry_state_get\s*\(\s*btmtk_data\s*\)\s*;\s*"
            r"if\s*\(\s*!retry\s*\)\s*return\s+-ENOMEM\s*;\s*"
            r"fallthrough\s*;\s*case\s+0x7961\s*:",
            re.DOTALL,
        )
        self.assertRegex(
            self.btmtk_c,
            pattern,
            "MT7922/MT7925 setup must obtain the retry state before the shared 79xx path",
        )

    def test_no_test_and_set_bit_on_fw_download_failure(self):
        """Ensure the old single-bit test_and_set_bit is not used on firmware download failure."""
        fw_setup_call = self.btmtk_c.find("btmtk_setup_firmware_79xx")
        self.assertNotEqual(fw_setup_call, -1, "btmtk_setup_firmware_79xx call should exist")

        block = self.btmtk_c[fw_setup_call : fw_setup_call + 600]
        self.assertNotIn(
            "test_and_set_bit",
            block,
            "Firmware download failure path must not use test_and_set_bit",
        )

    def test_fw_failure_bounded_reset(self):
        """Ensure MT7925 and MT7922 firmware download failure checks retry limit before reset."""
        pattern = re.compile(
            r"if\s*\(\s*(?:dev_id\s*==\s*0x7925\s*\|\|\s*dev_id\s*==\s*0x7922|dev_id\s*==\s*0x7922\s*\|\|\s*dev_id\s*==\s*0x7925)\s*\)\s*\{[^}]*fw_dl_retries\s*<\s*fw_dl_retry_count[^}]*btmtk_reset_sync\s*\(\s*hdev\s*\)\s*;",
            re.DOTALL,
        )
        self.assertRegex(
            self.btmtk_c,
            pattern,
            "MT7925/MT7922 failure path must guard btmtk_reset_sync with fw_dl_retries < fw_dl_retry_count",
        )
        self.assertNotIn(
            "BTMTK_FW_DL_MAX_RETRIES",
            self.btmtk_c,
            "Firmware download retry path must use fw_dl_retry_count, not a fixed macro",
        )

    def test_fw_dl_retry_count_module_param(self):
        """Ensure fw_dl_retry_count is a bounded module parameter documented for modinfo."""
        self.assertRegex(
            self.btmtk_c,
            re.compile(
                r"static\s+unsigned\s+int\s+fw_dl_retry_count\s*=\s*BTMTK_FW_DL_RETRY_DEFAULT\s*;"
            ),
            "fw_dl_retry_count must default to BTMTK_FW_DL_RETRY_DEFAULT",
        )
        self.assertRegex(
            self.btmtk_c,
            re.compile(
                r"param_set_uint_minmax\s*\(\s*val\s*,\s*kp\s*,\s*"
                r"BTMTK_FW_DL_RETRY_MIN\s*,\s*BTMTK_FW_DL_RETRY_MAX\s*\)"
            ),
            "Setter must reject values outside BTMTK_FW_DL_RETRY_MIN..MAX",
        )
        self.assertRegex(
            self.btmtk_c,
            re.compile(
                r"module_param_cb\s*\(\s*fw_dl_retry_count\s*,\s*"
                r"&btmtk_fw_dl_retry_count_ops\s*,\s*&fw_dl_retry_count\s*,\s*0644\s*\)"
            ),
            "fw_dl_retry_count must be registered with module_param_cb",
        )
        self.assertRegex(
            self.btmtk_c,
            re.compile(r"__MODULE_PARM_TYPE\s*\(\s*fw_dl_retry_count\s*,\s*\"uint\"\s*\)"),
            "modinfo must report fw_dl_retry_count as uint",
        )
        desc = re.search(
            r"MODULE_PARM_DESC\s*\(\s*fw_dl_retry_count\s*,\s*\"([^\"]+)\"\s*\)",
            self.btmtk_c,
        )
        self.assertIsNotNone(desc, "MODULE_PARM_DESC(fw_dl_retry_count, ...) is required for modinfo")
        self.assertEqual(desc.group(1), FW_DL_RETRY_PARM_DESC)

    def test_readme_documents_fw_dl_retry_param(self):
        """Ensure the README documents the parameter name, default, bounds, and modinfo."""
        self.assertIn("fw_dl_retry_count", self.readme)
        self.assertIn("modinfo", self.readme)
        self.assertIn(str(FW_DL_RETRY_DEFAULT), self.readme)
        self.assertRegex(
            self.readme,
            rf"{FW_DL_RETRY_MIN}\s*-\s*{FW_DL_RETRY_MAX}",
        )
        self.assertIn("/sys/module/btmtk/parameters/fw_dl_retry_count", self.readme)
        self.assertIn("MT7922", self.readme)
        self.assertIn("MT7925", self.readme)

    def test_mt7922_included_in_fw_retry(self):
        """Ensure MT7922 (0x7922) is included in firmware download recovery."""
        pattern = re.compile(
            r"if\s*\([^)]*0x7922[^)]*\)\s*\{[^}]*fw_dl_retries\s*<\s*fw_dl_retry_count",
            re.DOTALL,
        )
        self.assertRegex(
            self.btmtk_c,
            pattern,
            "btmtk.c must include MT7922 (0x7922) in firmware download retry logic",
        )

    def test_fw_failure_increments_counter(self):
        """Ensure fw_dl_retries is incremented when requesting a reset."""
        pattern = re.compile(
            r"fw_dl_retries\s*\+\+|fw_dl_retries\s*\+=\s*1",
        )
        self.assertRegex(
            self.btmtk_c,
            pattern,
            "fw_dl_retries must be incremented when reset is requested",
        )

    def test_wmt_timeout_bounded_reset(self):
        """Ensure MT7925 WMT func-ctrl timeout checks retry limit before reset."""
        pattern = re.compile(
            r"if\s*\(\s*dev_id\s*==\s*0x7925\s*&&\s*err\s*==\s*-ETIMEDOUT\s*\)\s*\{[^}]*wmt_retries\s*<\s*BTMTK_WMT_MAX_RETRIES[^}]*btmtk_reset_sync\s*\(\s*hdev\s*\)\s*;",
            re.DOTALL,
        )
        self.assertRegex(
            self.btmtk_c,
            pattern,
            "MT7925 WMT func ctrl timeout path must guard btmtk_reset_sync with wmt_retries < BTMTK_WMT_MAX_RETRIES",
        )

    def test_wmt_timeout_increments_counter(self):
        """Ensure wmt_retries is incremented when requesting a reset on WMT func ctrl timeout."""
        pattern = re.compile(
            r"wmt_retries\s*\+\+|wmt_retries\s*\+=\s*1",
        )
        self.assertRegex(
            self.btmtk_c,
            pattern,
            "wmt_retries must be incremented when reset is requested on WMT timeout",
        )

    def test_limit_reached_logging(self):
        """Ensure clear logging when firmware download and WMT retry limits are reached."""
        self.assertIn(
            "firmware download failed: max retries",
            self.btmtk_c.lower(),
            "btmtk.c must log clearly when firmware download max retries is reached",
        )
        self.assertIn(
            "wmt func ctrl failed: max retries",
            self.btmtk_c.lower(),
            "btmtk.c must log clearly when WMT func ctrl max retries is reached",
        )

    def test_counter_reset_on_setup_completion(self):
        """Ensure retry counters are reset to 0 once setup fully completes."""
        pattern = re.compile(
            r"hci_set_aosp_capable\s*\(\s*hdev\s*\)\s*;\s*"
            r"if\s*\(\s*retry\s*\)\s*\{\s*"
            r"retry->fw_dl_retries\s*=\s*0\s*;\s*"
            r"retry->wmt_retries\s*=\s*0\s*;\s*\}",
        )
        self.assertRegex(
            self.btmtk_c,
            pattern,
            "Setup completion path must reset both retry counters to 0 "
            "(retry is NULL for chips without reset recovery, e.g. MT7961)",
        )
        self.assertNotRegex(
            self.btmtk_c,
            r"btmtk_data->(?:fw_dl_retries|wmt_retries)",
            "Retry counters must not be accessed through struct btmtk_data",
        )

    def test_unaligned_include_guarded(self):
        """Ensure btmtk.c includes <linux/version.h> and guards unaligned.h for pre-6.12 kernels."""
        self.assertIn(
            "#include <linux/version.h>",
            self.btmtk_c,
            "btmtk.c must include <linux/version.h>",
        )

        pattern = re.compile(
            r"#if\s+LINUX_VERSION_CODE\s*>=\s*KERNEL_VERSION\s*\(\s*6\s*,\s*12\s*,\s*0\s*\)\s*"
            r"#\s*include\s*<linux/unaligned\.h>\s*"
            r"#\s*else\s*"
            r"#\s*include\s*<asm/unaligned\.h>\s*"
            r"#\s*endif",
            re.MULTILINE,
        )
        self.assertRegex(
            self.btmtk_c,
            pattern,
            "btmtk.c must guard <linux/unaligned.h> with LINUX_VERSION_CODE >= KERNEL_VERSION(6, 12, 0) and fallback to <asm/unaligned.h>",
        )

    def test_unaligned_preprocessor_branch_selection(self):
        """Prove the unaligned.h guard selects asm/ vs linux/ without needing older kernel headers."""
        match = re.search(
            r"(#if\s+LINUX_VERSION_CODE\s*>=\s*KERNEL_VERSION\s*\(\s*6\s*,\s*12\s*,\s*0\s*\)\s*"
            r"#\s*include\s*<linux/unaligned\.h>\s*"
            r"#\s*else\s*"
            r"#\s*include\s*<asm/unaligned\.h>\s*"
            r"#\s*endif)",
            self.btmtk_c,
            re.MULTILINE,
        )
        self.assertIsNotNone(match, "unaligned.h version guard block must be present in btmtk.c")
        guard_block = match.group(1)

        # KERNEL_VERSION(a,b,c) == ((a)<<16) + ((b)<<8) + (c)
        cases = [
            ("6.11.0", (6 << 16) + (11 << 8) + 0, "asm/unaligned.h", "linux/unaligned.h"),
            ("6.12.0", (6 << 16) + (12 << 8) + 0, "linux/unaligned.h", "asm/unaligned.h"),
        ]

        with tempfile.TemporaryDirectory(prefix="mt7925-unaligned-") as tmp:
            linux_dir = os.path.join(tmp, "linux")
            asm_dir = os.path.join(tmp, "asm")
            os.makedirs(linux_dir)
            os.makedirs(asm_dir)
            with open(os.path.join(linux_dir, "unaligned.h"), "w", encoding="utf-8") as f:
                f.write("int mt7925_unaligned_stub_linux;\n")
            with open(os.path.join(asm_dir, "unaligned.h"), "w", encoding="utf-8") as f:
                f.write("int mt7925_unaligned_stub_asm;\n")

            for label, version_code, expect_path, forbid_path in cases:
                with self.subTest(kernel=label, expect=expect_path):
                    src = os.path.join(tmp, f"probe_{label.replace('.', '_')}.c")
                    with open(src, "w", encoding="utf-8") as f:
                        f.write(
                            textwrap.dedent(
                                f"""\
                                #define LINUX_VERSION_CODE {version_code}
                                #define KERNEL_VERSION(a,b,c) (((a) << 16) + ((b) << 8) + (c))
                                {guard_block}
                                """
                            )
                        )
                    # Keep line markers so the chosen include path appears in stdout.
                    res = subprocess.run(
                        ["gcc", "-E", f"-I{tmp}", src],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(
                        res.returncode,
                        0,
                        f"gcc -E failed for simulated {label}:\n{res.stderr}",
                    )
                    self.assertIn(
                        expect_path,
                        res.stdout,
                        f"Simulated {label} must expand include of <{expect_path}>",
                    )
                    self.assertNotIn(
                        forbid_path,
                        res.stdout,
                        f"Simulated {label} must not expand include of <{forbid_path}>",
                    )
                    if expect_path.startswith("asm/"):
                        self.assertIn("mt7925_unaligned_stub_asm", res.stdout)
                        self.assertNotIn("mt7925_unaligned_stub_linux", res.stdout)
                    else:
                        self.assertIn("mt7925_unaligned_stub_linux", res.stdout)
                        self.assertNotIn("mt7925_unaligned_stub_asm", res.stdout)

    def test_kmalloc_obj_guarded(self):
        """Ensure kmalloc_obj is gated for Linux 7.0+ with kmalloc fallback on older kernels."""
        pattern = re.compile(
            r"#if\s+LINUX_VERSION_CODE\s*>=\s*KERNEL_VERSION\s*\(\s*7\s*,\s*0\s*,\s*0\s*\)\s*"
            r"dr\s*=\s*kmalloc_obj\s*\(\s*\*dr\s*\)\s*;\s*"
            r"#\s*else\s*"
            r"dr\s*=\s*kmalloc\s*\(\s*sizeof\s*\(\s*\*dr\s*\)\s*,\s*GFP_KERNEL\s*\)\s*;\s*"
            r"#\s*endif",
            re.MULTILINE,
        )
        self.assertRegex(
            self.btmtk_c,
            pattern,
            "btmtk.c must guard kmalloc_obj with LINUX_VERSION_CODE >= KERNEL_VERSION(7, 0, 0) "
            "and fall back to kmalloc(sizeof(*dr), GFP_KERNEL)",
        )

    def test_coredump_timeout_guarded_for_kernels_without_dev_coredump(self):
        """Linux 6.4 has no hdev->dump member unless CONFIG_DEV_COREDUMP is set."""
        # Count uses in code only; the comment beside the guard names the member too.
        code = re.sub(r"/\*[\s\S]*?\*/", "", self.btmtk_c)
        uses = re.findall(r"hdev->dump\b", code)
        self.assertEqual(len(uses), 1, "hdev->dump must only be used in the guarded block")
        self.assertRegex(
            self.btmtk_c,
            r"#ifdef CONFIG_DEV_COREDUMP\n"
            r"(?:\t\t/\*[\s\S]*?\*/\n)?"
            r"\t\tschedule_delayed_work\(&hdev->dump\.dump_timeout,\n"
            r"\t\t\t\t      msecs_to_jiffies\(5000\)\);\n"
            r"#endif\n",
        )
        # The guarded block is only reachable when the early return is not taken.
        body = self.btmtk_c.split("int btmtk_process_coredump(", 1)[1]
        self.assertLess(
            body.index("if (!IS_ENABLED(CONFIG_DEV_COREDUMP)) {"),
            body.index("#ifdef CONFIG_DEV_COREDUMP"),
        )

    def test_min_kernel_version_error_guard(self):
        """Ensure btmtk.c guards against kernels older than 6.4 with a compile-time #error."""
        pattern = re.compile(
            r"#if\s+LINUX_VERSION_CODE\s*<\s*KERNEL_VERSION\s*\(\s*6\s*,\s*4\s*,\s*0\s*\)\s*"
            r"#\s*error\s+\"mt7925-bt-recovery requires Linux 6\.4 or newer \(Bluetooth devcoredump API\)\"\s*"
            r"#\s*endif",
            re.MULTILINE,
        )
        self.assertRegex(
            self.btmtk_c,
            pattern,
            "btmtk.c must include compile-time guard for LINUX_VERSION_CODE < KERNEL_VERSION(6, 4, 0)",
        )

    def test_dkms_build_exclusive_kernel(self):
        """Ensure dkms.conf defines BUILD_EXCLUSIVE_KERNEL matching 6.4+ and rejecting older kernels."""
        match = re.search(r'BUILD_EXCLUSIVE_KERNEL=["\']([^"\']+)["\']', self.dkms_conf)
        self.assertIsNotNone(
            match, "BUILD_EXCLUSIVE_KERNEL must be defined in dkms.conf"
        )
        pattern_str = match.group(1)
        regex = re.compile(pattern_str)

        test_cases = [
            ("6.1.0-53-amd64", False),
            ("6.3.9", False),
            ("6.4.0", True),
            ("6.8.0-146-generic", True),
            ("6.12.1", True),
            ("6.17.0-42-generic", True),
            ("7.0.0-38-generic", True),
            ("10.1.0", True),
            ("5.15.0-76-generic", False),
            ("6.0.0", False),
            ("6.10.0", True),
            ("6.19.0", True),
        ]

        for ver_str, should_accept in test_cases:
            with self.subTest(version=ver_str, should_accept=should_accept):
                # re.search mimics bash [[ $kernelver =~ $BUILD_EXCLUSIVE_KERNEL ]]
                matched = bool(regex.search(ver_str))
                self.assertEqual(
                    matched,
                    should_accept,
                    f"BUILD_EXCLUSIVE_KERNEL regex '{pattern_str}' "
                    f"{'should accept' if should_accept else 'should reject'} '{ver_str}'",
                )

    def test_dkms_uses_native_signing_without_post_build_hook(self):
        """DKMS native signing must handle the installed copy before its build hook runs."""
        self.assertNotRegex(self.dkms_conf, r'(?m)^POST_BUILD=')
        self.assertIn("DKMS 3.0.4", self.readme)
        self.assertIn("2.8.x packages already auto-sign", self.readme)
        self.assertIn("/etc/dkms/framework.conf.d/mt7925-bt-recovery.conf", self.readme)


class TestBoundedRetryLogicModel(unittest.TestCase):
    """Python behavioral simulation of the bounded retry logic."""

    MAX_RETRIES = 3

    class BtkMtkDevice:
        def __init__(self, dev_id=0x7925, fw_dl_retry_count=FW_DL_RETRY_DEFAULT):
            self.dev_id = dev_id
            self.fw_dl_retry_count = fw_dl_retry_count
            self.fw_dl_retries = 0
            self.wmt_retries = 0
            self.reset_count = 0

        def setup_fw_handler(self, fw_err):
            if fw_err < 0:
                if self.dev_id in (0x7925, 0x7922):
                    if self.fw_dl_retries < self.fw_dl_retry_count:
                        self.fw_dl_retries += 1
                        self.reset_count += 1
                    else:
                        pass  # Limit reached: no reset
                return fw_err
            return 0

        def setup_wmt_handler(self, wmt_err):
            if wmt_err < 0:
                if self.dev_id == 0x7925 and wmt_err == -110:
                    if self.wmt_retries < TestBoundedRetryLogicModel.MAX_RETRIES:
                        self.wmt_retries += 1
                        self.reset_count += 1
                    else:
                        pass  # Limit reached: no reset
                return wmt_err
            return 0

        def setup_complete(self):
            self.fw_dl_retries = 0
            self.wmt_retries = 0

    def test_repeated_failures_bounded_at_max(self):
        dev = self.BtkMtkDevice()
        for i in range(1, self.MAX_RETRIES + 1):
            ret = dev.setup_fw_handler(-110)
            self.assertEqual(ret, -110)
            self.assertEqual(dev.reset_count, i)
            self.assertEqual(dev.fw_dl_retries, i)

        # Additional failures after reaching max do not trigger further resets
        for _ in range(5):
            ret = dev.setup_fw_handler(-110)
            self.assertEqual(ret, -110)
            self.assertEqual(dev.reset_count, self.MAX_RETRIES)
            self.assertEqual(dev.fw_dl_retries, self.MAX_RETRIES)

    def test_setup_success_rearms_recovery(self):
        dev = self.BtkMtkDevice()
        # Fail twice
        dev.setup_fw_handler(-110)
        dev.setup_fw_handler(-110)
        self.assertEqual(dev.reset_count, 2)
        self.assertEqual(dev.fw_dl_retries, 2)

        # Setup succeeds
        self.assertEqual(dev.setup_fw_handler(0), 0)
        dev.setup_complete()
        self.assertEqual(dev.fw_dl_retries, 0)
        self.assertEqual(dev.reset_count, 2)

        # Recovery is re-armed: next failures trigger resets up to MAX
        for i in range(1, self.MAX_RETRIES + 1):
            dev.setup_fw_handler(-110)
            self.assertEqual(dev.reset_count, 2 + i)
            self.assertEqual(dev.fw_dl_retries, i)

        # Stops after MAX
        dev.setup_fw_handler(-110)
        self.assertEqual(dev.reset_count, 2 + self.MAX_RETRIES)

    def test_exhaustion_then_success_rearms(self):
        dev = self.BtkMtkDevice()
        for _ in range(self.MAX_RETRIES + 2):
            dev.setup_fw_handler(-110)
        self.assertEqual(dev.reset_count, self.MAX_RETRIES)

        dev.setup_fw_handler(0)
        dev.setup_complete()
        self.assertEqual(dev.fw_dl_retries, 0)

        dev.setup_fw_handler(-110)
        self.assertEqual(dev.reset_count, self.MAX_RETRIES + 1)
        self.assertEqual(dev.fw_dl_retries, 1)

    def test_other_devices_do_not_reset(self):
        dev = self.BtkMtkDevice(dev_id=0x7961)
        ret = dev.setup_fw_handler(-110)
        self.assertEqual(ret, -110)
        self.assertEqual(dev.reset_count, 0)
        self.assertEqual(dev.fw_dl_retries, 0)

    def test_mt7922_repeated_failures_bounded_at_max(self):
        dev = self.BtkMtkDevice(dev_id=0x7922)
        for i in range(1, self.MAX_RETRIES + 1):
            ret = dev.setup_fw_handler(-110)
            self.assertEqual(ret, -110)
            self.assertEqual(dev.reset_count, i)
            self.assertEqual(dev.fw_dl_retries, i)

        # Additional failures after reaching max do not trigger further resets
        for _ in range(5):
            ret = dev.setup_fw_handler(-110)
            self.assertEqual(ret, -110)
            self.assertEqual(dev.reset_count, self.MAX_RETRIES)
            self.assertEqual(dev.fw_dl_retries, self.MAX_RETRIES)

    def test_mt7922_setup_success_rearms_recovery(self):
        dev = self.BtkMtkDevice(dev_id=0x7922)
        # Fail twice
        dev.setup_fw_handler(-110)
        dev.setup_fw_handler(-110)
        self.assertEqual(dev.reset_count, 2)
        self.assertEqual(dev.fw_dl_retries, 2)

        # Setup succeeds
        self.assertEqual(dev.setup_fw_handler(0), 0)
        dev.setup_complete()
        self.assertEqual(dev.fw_dl_retries, 0)
        self.assertEqual(dev.reset_count, 2)

        # Recovery is re-armed: next failures trigger resets up to MAX
        for i in range(1, self.MAX_RETRIES + 1):
            dev.setup_fw_handler(-110)
            self.assertEqual(dev.reset_count, 2 + i)
            self.assertEqual(dev.fw_dl_retries, i)

        # Stops after MAX
        dev.setup_fw_handler(-110)
        self.assertEqual(dev.reset_count, 2 + self.MAX_RETRIES)

    def test_mt7922_exhaustion_then_success_rearms(self):
        dev = self.BtkMtkDevice(dev_id=0x7922)
        for _ in range(self.MAX_RETRIES + 2):
            dev.setup_fw_handler(-110)
        self.assertEqual(dev.reset_count, self.MAX_RETRIES)

        dev.setup_fw_handler(0)
        dev.setup_complete()
        self.assertEqual(dev.fw_dl_retries, 0)

        dev.setup_fw_handler(-110)
        self.assertEqual(dev.reset_count, self.MAX_RETRIES + 1)
        self.assertEqual(dev.fw_dl_retries, 1)

    def test_wmt_repeated_timeouts_bounded_at_max(self):
        dev = self.BtkMtkDevice()
        for i in range(1, self.MAX_RETRIES + 1):
            ret = dev.setup_wmt_handler(-110)
            self.assertEqual(ret, -110)
            self.assertEqual(dev.reset_count, i)
            self.assertEqual(dev.wmt_retries, i)

        # Additional timeouts after reaching max do not trigger further resets
        for _ in range(5):
            ret = dev.setup_wmt_handler(-110)
            self.assertEqual(ret, -110)
            self.assertEqual(dev.reset_count, self.MAX_RETRIES)
            self.assertEqual(dev.wmt_retries, self.MAX_RETRIES)

    def test_wmt_non_timeout_does_not_reset(self):
        dev = self.BtkMtkDevice()
        ret = dev.setup_wmt_handler(-22)
        self.assertEqual(ret, -22)
        self.assertEqual(dev.reset_count, 0)
        self.assertEqual(dev.wmt_retries, 0)

        ret = dev.setup_wmt_handler(-5)
        self.assertEqual(ret, -5)
        self.assertEqual(dev.reset_count, 0)
        self.assertEqual(dev.wmt_retries, 0)

    def test_wmt_setup_success_rearms_recovery(self):
        dev = self.BtkMtkDevice()
        # Timeout twice
        dev.setup_wmt_handler(-110)
        dev.setup_wmt_handler(-110)
        self.assertEqual(dev.reset_count, 2)
        self.assertEqual(dev.wmt_retries, 2)

        # Setup succeeds
        self.assertEqual(dev.setup_wmt_handler(0), 0)
        dev.setup_complete()
        self.assertEqual(dev.wmt_retries, 0)
        self.assertEqual(dev.reset_count, 2)

        # Recovery is re-armed: next timeouts trigger resets up to MAX
        for i in range(1, self.MAX_RETRIES + 1):
            dev.setup_wmt_handler(-110)
            self.assertEqual(dev.reset_count, 2 + i)
            self.assertEqual(dev.wmt_retries, i)

        # Stops after MAX
        dev.setup_wmt_handler(-110)
        self.assertEqual(dev.reset_count, 2 + self.MAX_RETRIES)

    def test_wmt_exhaustion_then_success_rearms(self):
        dev = self.BtkMtkDevice()
        for _ in range(self.MAX_RETRIES + 2):
            dev.setup_wmt_handler(-110)
        self.assertEqual(dev.reset_count, self.MAX_RETRIES)

        dev.setup_wmt_handler(0)
        dev.setup_complete()
        self.assertEqual(dev.wmt_retries, 0)

        dev.setup_wmt_handler(-110)
        self.assertEqual(dev.reset_count, self.MAX_RETRIES + 1)
        self.assertEqual(dev.wmt_retries, 1)

    def test_wmt_other_devices_do_not_reset(self):
        dev = self.BtkMtkDevice(dev_id=0x7961)
        ret = dev.setup_wmt_handler(-110)
        self.assertEqual(ret, -110)
        self.assertEqual(dev.reset_count, 0)
        self.assertEqual(dev.wmt_retries, 0)

    def test_fw_retry_param_limits_both_devices(self):
        """Non-default fw_dl_retry_count values bound MT7925 and MT7922 resets."""
        for dev_id in (0x7925, 0x7922):
            for limit in (FW_DL_RETRY_MIN, 1, 5, FW_DL_RETRY_MAX):
                with self.subTest(dev_id=hex(dev_id), limit=limit):
                    dev = self.BtkMtkDevice(dev_id=dev_id, fw_dl_retry_count=limit)
                    for i in range(1, limit + 1):
                        ret = dev.setup_fw_handler(-110)
                        self.assertEqual(ret, -110)
                        self.assertEqual(dev.reset_count, i)
                        self.assertEqual(dev.fw_dl_retries, i)
                    ret = dev.setup_fw_handler(-110)
                    self.assertEqual(ret, -110)
                    self.assertEqual(dev.reset_count, limit)
                    self.assertEqual(dev.fw_dl_retries, limit)

    def test_custom_fw_retry_count_rearms_after_success(self):
        dev = self.BtkMtkDevice(dev_id=0x7925, fw_dl_retry_count=2)
        dev.setup_fw_handler(-110)
        dev.setup_fw_handler(-110)
        dev.setup_fw_handler(-110)
        self.assertEqual(dev.reset_count, 2)
        self.assertEqual(dev.fw_dl_retries, 2)

        self.assertEqual(dev.setup_fw_handler(0), 0)
        dev.setup_complete()
        self.assertEqual(dev.fw_dl_retries, 0)

        dev.setup_fw_handler(-110)
        self.assertEqual(dev.reset_count, 3)
        self.assertEqual(dev.fw_dl_retries, 1)

    def test_fw_retry_param_does_not_change_wmt_limit(self):
        dev = self.BtkMtkDevice(fw_dl_retry_count=0)
        for i in range(1, self.MAX_RETRIES + 1):
            ret = dev.setup_wmt_handler(-110)
            self.assertEqual(ret, -110)
            self.assertEqual(dev.wmt_retries, i)
            self.assertEqual(dev.reset_count, i)
        dev.setup_wmt_handler(-110)
        self.assertEqual(dev.wmt_retries, self.MAX_RETRIES)
        self.assertEqual(dev.fw_dl_retries, 0)

    def test_fw_dl_retry_count_setter_bounds(self):
        """Mirror param_set_uint_minmax: keep the previous value when rejected."""
        current = FW_DL_RETRY_DEFAULT
        accepted = {
            "0": FW_DL_RETRY_MIN,
            "3": FW_DL_RETRY_DEFAULT,
            "10": FW_DL_RETRY_MAX,
            "10\n": FW_DL_RETRY_MAX,
            "0xA": 10,
            "0x0": 0,
        }
        for raw, expected in accepted.items():
            with self.subTest(raw=raw):
                current = set_fw_dl_retry_count(current, raw)
                self.assertEqual(current, expected)

        rejected = ["11", "11\n", "100", "-1", "foo", "", "0xB", "08", " 5", "+5"]
        for raw in rejected:
            with self.subTest(raw=raw):
                kept = set_fw_dl_retry_count(current, raw)
                self.assertEqual(kept, current)


class TestCUnitTests(unittest.TestCase):
    """Builds and executes the C unit test runner."""

    def test_c_retry_logic(self):
        c_test_src = os.path.join(REPO_ROOT, "tests", "test_retry_logic.c")
        c_test_bin = os.path.join(REPO_ROOT, "tests", "test_retry_logic")

        build_cmd = ["gcc", "-Wall", "-Wextra", "-Werror", "-O2", c_test_src, "-o", c_test_bin]
        compile_res = subprocess.run(build_cmd, capture_output=True, text=True)
        self.assertEqual(
            compile_res.returncode,
            0,
            f"Failed to compile C unit tests:\n{compile_res.stderr}",
        )

        try:
            run_res = subprocess.run([c_test_bin], capture_output=True, text=True)
            self.assertEqual(
                run_res.returncode,
                0,
                f"C unit test failed:\n{run_res.stdout}\n{run_res.stderr}",
            )
        finally:
            if os.path.exists(c_test_bin):
                os.remove(c_test_bin)


class TestModuleSigning(unittest.TestCase):
    """Exercises the signing and MOK enrollment helper with temporary credentials."""

    @classmethod
    def setUpClass(cls):
        cls.script = os.path.join(REPO_ROOT, "scripts", "sign-module.sh")

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory(prefix="mt7925-signing-test-")
        self.addCleanup(self.tempdir.cleanup)
        self.tmp = self.tempdir.name
        self.config = os.path.join(self.tmp, "empty.conf")
        with open(self.config, "w", encoding="utf-8"):
            pass
        self.key = os.path.join(self.tmp, "mok.key")
        self.cert = os.path.join(self.tmp, "mok.crt")
        keygen = subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", self.key, "-out", self.cert, "-days", "1",
                "-subj", "/CN=Temporary MT7925 signing test/",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(keygen.returncode, 0, f"Temporary test key generation failed: {keygen.stderr}")
        os.chmod(self.key, 0o600)
        self.module = os.path.join(self.tmp, "btmtk.ko")
        with open(self.module, "wb") as module_file:
            module_file.write(b"temporary module fixture")
        self.env = os.environ.copy()
        for name in ("MOK_KEY", "MOK_CERT", "MOK_SIGNING_KEY", "MOK_CERTIFICATE", "KBUILD_SIGN_KEY", "KBUILD_SIGN_PIN", "SIGN_CONF", "HASH_ALGO", "SIGN_FILE", "kernelver", "MODULES_DIR"):
            self.env.pop(name, None)

    def run_signer(self, *args, env=None):
        return subprocess.run(
            [self.script, "--config", self.config, *args],
            capture_output=True,
            text=True,
            env=env or self.env,
            check=False,
        )

    def make_fake_sign_file(self):
        idx = len(os.listdir(self.tmp))
        log = os.path.join(self.tmp, f"sign-file-args-{idx}")
        fake_sign_file = os.path.join(self.tmp, f"sign-file-{idx}")
        with open(fake_sign_file, "w", encoding="utf-8") as tool:
            tool.write("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$SIGN_TEST_LOG\"\n")
        os.chmod(fake_sign_file, 0o755)
        return fake_sign_file, log

    def test_signing_skips_with_warning_when_not_configured(self):
        fake_bin = os.path.join(self.tmp, "fake-bin")
        os.makedirs(fake_bin)
        mokutil = os.path.join(fake_bin, "mokutil")
        with open(mokutil, "w", encoding="utf-8") as tool:
            tool.write("#!/bin/sh\necho 'SecureBoot disabled'\n")
        os.chmod(mokutil, 0o755)
        env = self.env.copy()
        env["PATH"] = fake_bin + os.pathsep + env.get("PATH", "")
        result = self.run_signer("sign", "--kernel", "6.12.0", "--module", self.module, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Secure Boot signing is not configured", result.stderr)
        self.assertIn("Skipping module signing", result.stderr)

    def test_configured_signing_calls_kernel_sign_file(self):
        fake_sign_file, log = self.make_fake_sign_file()
        env = self.env.copy()
        env["SIGN_TEST_LOG"] = log
        result = self.run_signer(
            "sign", "--key", self.key, "--cert", self.cert, "--kernel", "6.12.0",
            "--module", self.module, "--sign-file", fake_sign_file, env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Successfully signed", result.stdout)
        with open(log, encoding="utf-8") as recorded:
            self.assertEqual(recorded.read().splitlines(), ["sha256", self.key, self.cert, self.module])

    def test_incomplete_signing_configuration_fails_clearly(self):
        result = self.run_signer("sign", "--cert", self.cert)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("MOK_KEY is missing", result.stderr)

    def test_missing_configured_key_fails_clearly(self):
        missing_key = os.path.join(self.tmp, "missing.key")
        result = self.run_signer("sign", "--key", missing_key, "--cert", self.cert)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("MOK private key file not found", result.stderr)
        self.assertNotIn(missing_key, result.stderr)
        self.assertNotIn(missing_key, result.stdout)

    def test_private_key_permissions_refuses_insecure_modes(self):
        fake_sign_file, log = self.make_fake_sign_file()
        env = self.env.copy()
        env["SIGN_TEST_LOG"] = log
        for mode in (0o644, 0o666, 0o640, 0o700, 0o755):
            with self.subTest(mode=oct(mode)):
                os.chmod(self.key, mode)
                result = self.run_signer(
                    "sign", "--key", self.key, "--cert", self.cert, "--kernel", "6.12.0",
                    "--module", self.module, "--sign-file", fake_sign_file, env=env,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("insecure permissions", result.stderr)
                self.assertNotIn(self.key, result.stderr)
                self.assertNotIn(self.key, result.stdout)

    def test_private_key_permissions_accepts_0600_and_0400(self):
        fake_sign_file, log = self.make_fake_sign_file()
        env = self.env.copy()
        env["SIGN_TEST_LOG"] = log
        for mode in (0o600, 0o400):
            with self.subTest(mode=oct(mode)):
                os.chmod(self.key, mode)
                result = self.run_signer(
                    "sign", "--key", self.key, "--cert", self.cert, "--kernel", "6.12.0",
                    "--module", self.module, "--sign-file", fake_sign_file, env=env,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Successfully signed", result.stdout)

    def test_private_key_path_never_printed_on_missing_key(self):
        missing_key = os.path.join(self.tmp, "super-secret-key-path.priv")
        result = self.run_signer("sign", "--key", missing_key, "--cert", self.cert)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("MOK private key file not found", result.stderr)
        self.assertNotIn("super-secret-key-path", result.stderr)
        self.assertNotIn("super-secret-key-path", result.stdout)

    def test_kbuild_sign_pin_never_used_as_cert_and_never_printed(self):
        env = self.env.copy()
        env["KBUILD_SIGN_PIN"] = "PIN-MARKER-secret-passphrase-value"
        result = self.run_signer("sign", "--key", self.key, env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("MOK_CERT is missing", result.stderr)
        self.assertNotIn("PIN-MARKER-secret-passphrase-value", result.stderr)
        self.assertNotIn("PIN-MARKER-secret-passphrase-value", result.stdout)

    def test_secure_boot_enabled_fails_when_signing_not_configured(self):
        bin_dir = os.path.join(self.tmp, "bin-sb-on")
        os.makedirs(bin_dir, exist_ok=True)
        mock_mokutil = os.path.join(bin_dir, "mokutil")
        with open(mock_mokutil, "w", encoding="utf-8") as tool:
            tool.write("#!/bin/sh\necho 'SecureBoot enabled'\nexit 0\n")
        os.chmod(mock_mokutil, 0o755)
        env = self.env.copy()
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        result = self.run_signer("sign", "--kernel", "6.12.0", "--module", self.module, env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Secure Boot is enabled, but module signing is not configured", result.stderr)

    def test_secure_boot_disabled_skips_when_signing_not_configured(self):
        bin_dir = os.path.join(self.tmp, "bin-sb-off")
        os.makedirs(bin_dir, exist_ok=True)
        mock_mokutil = os.path.join(bin_dir, "mokutil")
        with open(mock_mokutil, "w", encoding="utf-8") as tool:
            tool.write("#!/bin/sh\necho 'SecureBoot disabled'\nexit 0\n")
        os.chmod(mock_mokutil, 0o755)
        env = self.env.copy()
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        result = self.run_signer("sign", "--kernel", "6.12.0", "--module", self.module, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Secure Boot signing is not configured", result.stderr)
        self.assertIn("Skipping module signing", result.stderr)

    def test_dkms_framework_conf_signing(self):
        fake_sign_file, log = self.make_fake_sign_file()
        conf = os.path.join(self.tmp, "framework.conf")
        with open(conf, "w", encoding="utf-8") as f:
            f.write(f'mok_signing_key="{self.key}"\n'
                    f'mok_certificate="{self.cert}"\n')
        env = self.env.copy()
        env["SIGN_TEST_LOG"] = log
        result = self.run_signer(
            "sign", "--config", conf, "--kernel", "6.12.0",
            "--module", self.module, "--sign-file", fake_sign_file, env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Successfully signed", result.stdout)
        with open(log, encoding="utf-8") as recorded:
            self.assertEqual(recorded.read().splitlines(), ["sha256", self.key, self.cert, self.module])

    def test_older_dkms_positional_arguments_supported(self):
        fake_sign_file, log = self.make_fake_sign_file()
        env = self.env.copy()
        env["SIGN_TEST_LOG"] = log
        result = self.run_signer(
            "6.12.0", self.module, "--key", self.key, "--cert", self.cert,
            "--sign-file", fake_sign_file, env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Successfully signed", result.stdout)
        with open(log, encoding="utf-8") as recorded:
            self.assertEqual(recorded.read().splitlines(), ["sha256", self.key, self.cert, self.module])

    def test_installed_module_search_order_prioritizes_updates_dkms(self):
        fake_sign_file, log = self.make_fake_sign_file()
        modules_dir = os.path.join(self.tmp, "lib", "modules")
        installed = os.path.join(modules_dir, "6.12.0", "updates", "dkms", "btmtk.ko")
        os.makedirs(os.path.dirname(installed), exist_ok=True)
        with open(installed, "wb") as f:
            f.write(b"installed module fixture")
        dummy_local = os.path.join(self.tmp, "btmtk.ko")
        with open(dummy_local, "wb") as f:
            f.write(b"local uninstalled fixture")

        env = self.env.copy()
        env["MODULES_DIR"] = modules_dir
        env["SIGN_TEST_LOG"] = log
        result = subprocess.run(
            [self.script, "--config", self.config, "sign", "--key", self.key, "--cert", self.cert,
             "--kernel", "6.12.0", "--sign-file", fake_sign_file],
            capture_output=True,
            text=True,
            cwd=self.tmp,
            env=env,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Successfully signed", result.stdout)
        with open(log, encoding="utf-8") as recorded:
            self.assertEqual(recorded.read().splitlines(), ["sha256", self.key, self.cert, installed])

    def test_missing_dkms_module_from_distro_bluetooth_cwd_fails_without_signing(self):
        fake_sign_file, log = self.make_fake_sign_file()
        modules_dir = os.path.join(self.tmp, "fake-modules")
        kernel = "6.12.0-fake"
        distro_dir = os.path.join(modules_dir, kernel, "kernel", "drivers", "bluetooth")
        os.makedirs(distro_dir)
        distro_module = os.path.join(distro_dir, "btmtk.ko")
        with open(distro_module, "wb") as f:
            f.write(b"distro in-tree module")

        env = self.env.copy()
        env["MODULES_DIR"] = modules_dir
        env["SIGN_TEST_LOG"] = log
        result = subprocess.run(
            [self.script, "--config", self.config, "sign", "--key", self.key, "--cert", self.cert,
             "--kernel", kernel, "--sign-file", fake_sign_file],
            capture_output=True,
            text=True,
            cwd=distro_dir,
            env=env,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("btmtk.ko module not found", result.stderr)
        with open(distro_module, "rb") as f:
            self.assertEqual(f.read(), b"distro in-tree module")
        self.assertFalse(os.path.exists(log), "sign-file must not run when no DKMS module is installed")

    def test_sign_compressed_xz_module(self):
        fake_sign_file = os.path.join(self.tmp, "sign-file-append")
        with open(fake_sign_file, "w", encoding="utf-8") as tool:
            tool.write("#!/bin/sh\nprintf 'SIGNED_MARKER' >> \"$4\"\n")
        os.chmod(fake_sign_file, 0o755)

        xz_mod = os.path.join(self.tmp, "btmtk.ko.xz")
        with lzma.open(xz_mod, "wb") as f:
            f.write(b"original raw kernel module")

        result = self.run_signer(
            "sign", "--key", self.key, "--cert", self.cert, "--kernel", "6.12.0",
            "--module", xz_mod, "--sign-file", fake_sign_file,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Successfully signed", result.stdout)

        with lzma.open(xz_mod, "rb") as f:
            content = f.read()
        self.assertEqual(content, b"original raw kernel moduleSIGNED_MARKER")
        with open(xz_mod, "rb") as raw_f:
            raw_bytes = raw_f.read()
        self.assertEqual(raw_bytes[7] & 0x0F, 0x01, "Recompressed module must use CRC32 check for kernel compatibility")

    def test_sign_compressed_gzip_module(self):
        fake_sign_file = os.path.join(self.tmp, "sign-file-gzip-append")
        with open(fake_sign_file, "w", encoding="utf-8") as tool:
            tool.write("#!/bin/sh\nprintf 'GZIP_SIGNED' >> \"$4\"\n")
        os.chmod(fake_sign_file, 0o755)

        gz_mod = os.path.join(self.tmp, "btmtk.ko.gz")
        with gzip.GzipFile(filename=gz_mod, mode="wb", mtime=0) as f:
            f.write(b"original gzip kernel module")

        result = self.run_signer(
            "sign", "--key", self.key, "--cert", self.cert, "--kernel", "6.12.0",
            "--module", gz_mod, "--sign-file", fake_sign_file,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Successfully signed", result.stdout)
        with gzip.open(gz_mod, "rb") as f:
            self.assertEqual(f.read(), b"original gzip kernel moduleGZIP_SIGNED")

    def test_sign_compressed_zst_module(self):
        bin_dir = os.path.join(self.tmp, "bin-zstd")
        os.makedirs(bin_dir, exist_ok=True)
        mock_zstd = os.path.join(bin_dir, "zstd")
        with open(mock_zstd, "w", encoding="utf-8") as tool:
            tool.write(
                "#!/bin/sh\n"
                "mode=''\n"
                "out=''\n"
                "inp=''\n"
                "while [ $# -gt 0 ]; do\n"
                "  case \"$1\" in\n"
                "    -d) mode='decompress'; shift ;;\n"
                "    -o) out=\"$2\"; shift 2 ;;\n"
                "    -q|-f|-c) shift ;;\n"
                "    *) inp=\"$1\"; shift ;;\n"
                "  esac\n"
                "done\n"
                "if [ \"$mode\" = 'decompress' ]; then\n"
                "  cat \"$inp\"\n"
                "else\n"
                "  cat \"$inp\" > \"$out\"\n"
                "fi\n"
            )
        os.chmod(mock_zstd, 0o755)

        fake_sign_file = os.path.join(self.tmp, "sign-file-zst-append")
        with open(fake_sign_file, "w", encoding="utf-8") as tool:
            tool.write("#!/bin/sh\nprintf 'ZST_SIGNED' >> \"$4\"\n")
        os.chmod(fake_sign_file, 0o755)

        zst_mod = os.path.join(self.tmp, "btmtk.ko.zst")
        with open(zst_mod, "wb") as f:
            f.write(b"zstd payload")

        env = self.env.copy()
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        result = self.run_signer(
            "sign", "--key", self.key, "--cert", self.cert, "--kernel", "6.12.0",
            "--module", zst_mod, "--sign-file", fake_sign_file, env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Successfully signed", result.stdout)
        with open(zst_mod, "rb") as f:
            content = f.read()
        self.assertEqual(content, b"zstd payloadZST_SIGNED")

    def test_hash_algo_allowlist_and_rejection(self):
        fake_sign_file, _ = self.make_fake_sign_file()
        for algo in ("sha256", "sha384", "sha512"):
            with self.subTest(algo=algo):
                log = os.path.join(self.tmp, f"log-hash-{algo}")
                env = self.env.copy()
                env["SIGN_TEST_LOG"] = log
                result = self.run_signer(
                    "sign", "--key", self.key, "--cert", self.cert, "--kernel", "6.12.0",
                    "--module", self.module, "--sign-file", fake_sign_file, "--hash", algo, env=env,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                with open(log, encoding="utf-8") as recorded:
                    self.assertEqual(recorded.read().splitlines()[0], algo)

        for bad in ("md5", "sha1", "$(touch /tmp/bad)"):
            with self.subTest(bad=bad):
                result = self.run_signer(
                    "sign", "--key", self.key, "--cert", self.cert, "--kernel", "6.12.0",
                    "--module", self.module, "--sign-file", fake_sign_file, "--hash", bad,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Invalid hash algorithm", result.stderr)

    def test_strip_inline_comments_from_config(self):
        fake_sign_file, log = self.make_fake_sign_file()
        conf = os.path.join(self.tmp, "commented.conf")
        with open(conf, "w", encoding="utf-8") as f:
            f.write(
                f"MOK_KEY={self.key} # inline private key comment\n"
                f"MOK_CERT=\"{self.cert}\" # inline certificate comment\n"
                f"HASH_ALGO=sha384 # inline hash comment\n"
            )
        env = self.env.copy()
        env["SIGN_TEST_LOG"] = log
        result = self.run_signer(
            "sign", "--config", conf, "--kernel", "6.12.0",
            "--module", self.module, "--sign-file", fake_sign_file, env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Successfully signed", result.stdout)
        with open(log, encoding="utf-8") as recorded:
            self.assertEqual(recorded.read().splitlines(), ["sha384", self.key, self.cert, self.module])

    def test_configured_sign_file_not_executable_fails(self):
        bad_sf = os.path.join(self.tmp, "non-exec-sign-file")
        with open(bad_sf, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(bad_sf, 0o644)
        result = self.run_signer(
            "sign", "--key", self.key, "--cert", self.cert, "--kernel", "6.12.0",
            "--module", self.module, "--sign-file", bad_sf,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Configured sign-file binary is not executable", result.stderr)
        self.assertNotIn("Kernel 'sign-file' tool not found", result.stderr)
        self.assertNotIn("Please install linux-headers", result.stderr)

    def test_require_consistent_credential_source(self):
        env = self.env.copy()
        env["MOK_CERT"] = self.cert
        result = self.run_signer("sign", "--key", self.key, "--module", self.module, env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("MOK_CERT is missing", result.stderr)

        env2 = self.env.copy()
        env2["MOK_KEY"] = self.key
        result = self.run_signer("sign", "--cert", self.cert, "--module", self.module, env=env2)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("MOK_KEY is missing", result.stderr)

        partial_conf = os.path.join(self.tmp, "partial.conf")
        with open(partial_conf, "w", encoding="utf-8") as f:
            f.write(f"MOK_KEY={self.key}\n")
        result = self.run_signer("sign", "--config", partial_conf, "--module", self.module)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("MOK_CERT is missing", result.stderr)

    def test_enroll_submits_certificate_to_mokutil(self):
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir)
        log = os.path.join(self.tmp, "mokutil-args")
        cert_copy = os.path.join(self.tmp, "mokutil-cert.der")
        mock_mokutil = os.path.join(bin_dir, "mokutil")
        with open(mock_mokutil, "w", encoding="utf-8") as tool:
            tool.write("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$MOK_TEST_LOG\"\ncp \"$2\" \"$MOK_TEST_COPY\"\n")
        os.chmod(mock_mokutil, 0o755)
        env = self.env.copy()
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        env["MOK_TEST_LOG"] = log
        env["MOK_TEST_COPY"] = cert_copy
        result = self.run_signer("enroll", "--cert", self.cert, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("MOK certificate staged for enrollment", result.stdout)
        with open(log, encoding="utf-8") as recorded:
            args = recorded.read().splitlines()
        self.assertEqual(args[0], "--import")
        self.assertTrue(args[1].endswith(".der"))
        self.assertTrue(os.path.isfile(cert_copy))
        self.assertGreater(os.path.getsize(cert_copy), 0)

    def test_sign_file_failure_returns_nonzero_exit_status(self):
        fake_sign_file = os.path.join(self.tmp, "sign-file-fail")
        with open(fake_sign_file, "w", encoding="utf-8") as tool:
            tool.write("#!/bin/sh\nexit 3\n")
        os.chmod(fake_sign_file, 0o755)

        result = self.run_signer(
            "sign", "--key", self.key, "--cert", self.cert, "--kernel", "6.12.0",
            "--module", self.module, "--sign-file", fake_sign_file,
        )
        self.assertEqual(result.returncode, 3)
        self.assertIn("Error: Failed to sign", result.stderr)
        self.assertIn("exit code 3", result.stderr)

    def test_sign_file_failure_compressed_module_returns_nonzero_exit_status(self):
        fake_sign_file = os.path.join(self.tmp, "sign-file-fail-comp")
        with open(fake_sign_file, "w", encoding="utf-8") as tool:
            tool.write("#!/bin/sh\nexit 7\n")
        os.chmod(fake_sign_file, 0o755)

        xz_mod = os.path.join(self.tmp, "btmtk_fail.ko.xz")
        with lzma.open(xz_mod, "wb") as f:
            f.write(b"raw module")

        result = self.run_signer(
            "sign", "--key", self.key, "--cert", self.cert, "--kernel", "6.12.0",
            "--module", xz_mod, "--sign-file", fake_sign_file,
        )
        self.assertEqual(result.returncode, 7)
        self.assertIn("Error: Failed to sign", result.stderr)
        self.assertIn("exit code 7", result.stderr)

    def test_mokutil_enroll_failure_returns_nonzero_exit_status(self):
        bin_dir = os.path.join(self.tmp, "bin-mok-fail")
        os.makedirs(bin_dir)
        mock_mokutil = os.path.join(bin_dir, "mokutil")
        with open(mock_mokutil, "w", encoding="utf-8") as tool:
            tool.write("#!/bin/sh\nexit 4\n")
        os.chmod(mock_mokutil, 0o755)
        env = self.env.copy()
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        result = self.run_signer("enroll", "--cert", self.cert, env=env)
        self.assertEqual(result.returncode, 4)
        self.assertIn("Error: mokutil --import failed with exit code 4", result.stderr)

    def test_never_signs_distro_kernel_module_when_dkms_module_missing(self):
        fake_sign_file, log = self.make_fake_sign_file()
        modules_dir = os.path.join(self.tmp, "distro-only", "lib", "modules")
        distro_mod = os.path.join(modules_dir, "6.12.0", "kernel", "drivers", "bluetooth", "btmtk.ko")
        os.makedirs(os.path.dirname(distro_mod), exist_ok=True)
        with open(distro_mod, "wb") as f:
            f.write(b"distro in-tree module")

        env = self.env.copy()
        env["MODULES_DIR"] = modules_dir
        env["SIGN_TEST_LOG"] = log
        scratch_cwd = os.path.join(self.tmp, "distro-only", "scratch")
        os.makedirs(scratch_cwd, exist_ok=True)

        result = subprocess.run(
            [self.script, "--config", self.config, "sign", "--key", self.key, "--cert", self.cert,
             "--kernel", "6.12.0", "--sign-file", fake_sign_file],
            capture_output=True,
            text=True,
            cwd=scratch_cwd,
            env=env,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("btmtk.ko module not found for kernel 6.12.0", result.stderr)
        self.assertFalse(os.path.exists(log), "Distro module must not be signed")
        with open(distro_mod, "rb") as f:
            self.assertEqual(f.read(), b"distro in-tree module")

    def test_fallback_search_rejects_bak_and_non_module_suffixes(self):
        fake_sign_file, log = self.make_fake_sign_file()
        modules_dir = os.path.join(self.tmp, "bak-only", "lib", "modules")
        bak_file = os.path.join(modules_dir, "6.12.0", "updates", "dkms", "btmtk.ko.bak")
        os.makedirs(os.path.dirname(bak_file), exist_ok=True)
        with open(bak_file, "wb") as f:
            f.write(b"backup module")

        env = self.env.copy()
        env["MODULES_DIR"] = modules_dir
        env["SIGN_TEST_LOG"] = log
        scratch_cwd = os.path.join(self.tmp, "bak-only", "scratch")
        os.makedirs(scratch_cwd, exist_ok=True)

        result = subprocess.run(
            [self.script, "--config", self.config, "sign", "--key", self.key, "--cert", self.cert,
             "--kernel", "6.12.0", "--sign-file", fake_sign_file],
            capture_output=True,
            text=True,
            cwd=scratch_cwd,
            env=env,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("btmtk.ko module not found for kernel 6.12.0", result.stderr)
        self.assertFalse(os.path.exists(log), ".bak file must not be signed")
        with open(bak_file, "rb") as f:
            self.assertEqual(f.read(), b"backup module")

    def test_module_search_finds_dkms_destinations(self):
        fake_sign_file, log = self.make_fake_sign_file()
        for subdir in ("updates", "extra"):
            with self.subTest(subdir=subdir):
                modules_dir = os.path.join(self.tmp, f"dkms-{subdir}", "lib", "modules")
                mod_path = os.path.join(modules_dir, "6.12.0", subdir, "btmtk.ko")
                os.makedirs(os.path.dirname(mod_path), exist_ok=True)
                with open(mod_path, "wb") as f:
                    f.write(b"dkms module")

                env = self.env.copy()
                env["MODULES_DIR"] = modules_dir
                env["SIGN_TEST_LOG"] = log
                scratch_cwd = os.path.join(self.tmp, f"dkms-{subdir}", "scratch")
                os.makedirs(scratch_cwd, exist_ok=True)

                result = subprocess.run(
                    [self.script, "--config", self.config, "sign", "--key", self.key, "--cert", self.cert,
                     "--kernel", "6.12.0", "--sign-file", fake_sign_file],
                    capture_output=True,
                    text=True,
                    cwd=scratch_cwd,
                    env=env,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Successfully signed", result.stdout)
                with open(log, encoding="utf-8") as recorded:
                    self.assertEqual(recorded.read().splitlines(), ["sha256", self.key, self.cert, mod_path])

    def test_module_search_refuses_build_dir_module_when_uninstalled(self):
        fake_sign_file, log = self.make_fake_sign_file()
        build_dir = os.path.join(self.tmp, "build-dir-test")
        os.makedirs(build_dir, exist_ok=True)
        local_mod = os.path.join(build_dir, "btmtk.ko")
        with open(local_mod, "wb") as f:
            f.write(b"built uninstalled module")

        empty_modules_dir = os.path.join(self.tmp, "empty-modules", "lib", "modules")
        os.makedirs(empty_modules_dir, exist_ok=True)

        env = self.env.copy()
        env["MODULES_DIR"] = empty_modules_dir
        env["SIGN_TEST_LOG"] = log

        result = subprocess.run(
            [self.script, "--config", self.config, "sign", "--key", self.key, "--cert", self.cert,
             "--kernel", "6.12.0", "--sign-file", fake_sign_file],
            capture_output=True,
            text=True,
            cwd=build_dir,
            env=env,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("btmtk.ko module not found", result.stderr)
        with open(local_mod, "rb") as f:
            self.assertEqual(f.read(), b"built uninstalled module")
        self.assertFalse(os.path.exists(log), "sign-file must not run when no DKMS module is installed")


class TestReleaseConsistencyScript(unittest.TestCase):
    """scripts/check-release-consistency.sh must reject every kind of version drift."""

    SCRIPT = os.path.join(REPO_ROOT, "scripts", "check-release-consistency.sh")
    FILES = ("dkms.conf", "btmtk.c", "README.md")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="mt7925-release-")
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        for name in self.FILES:
            with open(os.path.join(REPO_ROOT, name), "r", encoding="utf-8") as f:
                self._write(name, f.read())
        with open(os.path.join(self.root, "dkms.conf"), "r", encoding="utf-8") as f:
            self.version = re.search(r'^PACKAGE_VERSION="([^"]+)"$', f.read(), re.MULTILINE).group(1)
        major, minor, patch = self.version.split(".")
        self.other = f"{major}.{minor}.{int(patch) + 1}"

    def _write(self, name, text):
        with open(os.path.join(self.root, name), "w", encoding="utf-8") as f:
            f.write(text)

    def _edit(self, name, old, new, count=-1):
        path = os.path.join(self.root, name)
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
        self.assertIn(old, text)
        self._write(name, text.replace(old, new, count))

    def _run(self, *args):
        env = dict(os.environ, REPO_ROOT=self.root)
        return subprocess.run(
            [self.SCRIPT, *args], capture_output=True, text=True, env=env, check=False
        )

    def test_script_is_executable(self):
        self.assertTrue(os.access(self.SCRIPT, os.X_OK))

    def test_current_tree_is_consistent(self):
        res = self._run()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(f"version {self.version} is consistent", res.stdout)

    def test_matching_tag_is_accepted(self):
        for tag in (f"v{self.version}", f"refs/tags/v{self.version}"):
            with self.subTest(tag=tag):
                res = self._run(tag)
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_mismatched_tag_is_rejected(self):
        for tag in (f"v{self.other}", self.version, f"v{self.version}-rc1", f"v{self.version}.1"):
            with self.subTest(tag=tag):
                res = self._run(tag)
                self.assertEqual(res.returncode, 1, res.stdout)
                self.assertIn("does not match", res.stderr)

    def test_dkms_bump_alone_is_rejected(self):
        self._edit("dkms.conf", f'PACKAGE_VERSION="{self.version}"', f'PACKAGE_VERSION="{self.other}"')
        res = self._run()
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("btmtk.c VERSION", res.stderr)
        self.assertIn("README.md names version", res.stderr)

    def test_module_version_drift_is_rejected(self):
        self._edit("btmtk.c", f'"{self.version}"', f'"{self.other}"')
        res = self._run()
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("btmtk.c VERSION", res.stderr)
        self.assertNotIn("README.md", res.stderr)

    def test_single_stale_readme_path_is_rejected(self):
        self._edit(
            "README.md",
            f"sudo dkms install -m mt7925-bt-recovery -v {self.version}",
            f"sudo dkms install -m mt7925-bt-recovery -v {self.other}",
            count=1,
        )
        res = self._run()
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn(f"README.md names version {self.other}", res.stderr)
        self.assertNotIn("btmtk.c", res.stderr)

    def test_malformed_or_missing_package_version_is_rejected(self):
        self._edit("dkms.conf", f'PACKAGE_VERSION="{self.version}"', 'PACKAGE_VERSION="0.2"')
        res = self._run()
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("MAJOR.MINOR.PATCH", res.stderr)

        self._edit("dkms.conf", 'PACKAGE_VERSION="0.2"\n', "")
        res = self._run()
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("exactly once", res.stderr)

    def test_readme_without_versions_is_rejected(self):
        self._write("README.md", "# MT7925 Bluetooth recovery\n")
        res = self._run()
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("names no version", res.stderr)


class TestKernelModuleBuild(unittest.TestCase):
    """Verifies that the out-of-tree module builds cleanly against current kernel headers."""

    def test_module_compilation(self):
        # KDIR selects the kernel build tree, as it does for `make all`. CI sets
        # it so the build does not depend on the kernel the runner booted.
        kdir_override = os.environ.get("KDIR")
        if kdir_override:
            self.assertTrue(
                os.path.isdir(kdir_override),
                f"KDIR is set to {kdir_override}, which is not a directory",
            )
        kver = subprocess.check_output(["uname", "-r"], text=True).strip()
        kbuild_dir = kdir_override or f"/lib/modules/{kver}/build"

        if not os.path.isdir(kbuild_dir):
            import glob

            for cand in sorted(glob.glob("/lib/modules/*/build")):
                if os.path.isdir(cand):
                    kbuild_dir = cand
                    break

        if not os.path.isdir(kbuild_dir):
            self.skipTest(f"Kernel build headers not found at {kbuild_dir}")

        try:
            build_res = subprocess.run(
                ["make", "-C", kbuild_dir, f"M={REPO_ROOT}", "modules"],
                capture_output=True,
                text=True,
                cwd=REPO_ROOT,
            )
            self.assertEqual(
                build_res.returncode,
                0,
                f"Kernel module build failed:\nSTDOUT:\n{build_res.stdout}\nSTDERR:\n{build_res.stderr}",
            )

            ko_file = os.path.join(REPO_ROOT, "btmtk.ko")
            self.assertTrue(os.path.isfile(ko_file), "btmtk.ko was not produced")

            with open(ko_file, "rb") as ko:
                modinfo = ko.read().decode("latin1")
            self.assertIn(
                "fw_dl_retry_count:" + FW_DL_RETRY_PARM_DESC,
                modinfo,
                "btmtk.ko modinfo must document fw_dl_retry_count, its default, and its range",
            )
            self.assertIn(
                "fw_dl_retry_count:uint",
                modinfo,
                "btmtk.ko modinfo must type fw_dl_retry_count as uint",
            )
        finally:
            clean_res = subprocess.run(
                ["make", "-C", kbuild_dir, f"M={REPO_ROOT}", "clean"],
                capture_output=True,
                text=True,
                cwd=REPO_ROOT,
            )
            self.assertEqual(clean_res.returncode, 0, f"Clean failed:\n{clean_res.stderr}")

    def test_older_kernel_module_compilation(self):
        """Verifies compile-only build against older kernel headers in [6.4, 6.12) if available."""
        import glob

        candidates = set()
        for p in glob.glob("/lib/modules/*/build"):
            if os.path.isdir(p):
                candidates.add(os.path.realpath(p))
        for p in glob.glob("/usr/src/linux-headers-*"):
            if os.path.isdir(p):
                candidates.add(os.path.realpath(p))

        older_headers = []
        for path in sorted(candidates):
            ver = None
            for vh in [
                os.path.join(path, "include", "generated", "uapi", "linux", "version.h"),
                os.path.join(path, "include", "linux", "version.h"),
            ]:
                if os.path.isfile(vh):
                    with open(vh, "r", encoding="utf-8", errors="ignore") as f:
                        for line in f:
                            m_code = re.search(r"#define\s+LINUX_VERSION_CODE\s+(\d+)", line)
                            if m_code:
                                code = int(m_code.group(1))
                                ver = ((code >> 16) & 0xFF, (code >> 8) & 0xFF, code & 0xFF)
                                break
                    if ver:
                        break

            if not ver:
                name = os.path.basename(path)
                m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", name)
                if m:
                    ver = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))

            if ver and (6, 4, 0) <= ver < (6, 12, 0):
                older_headers.append((ver, path))

        if not older_headers:
            self.skipTest(
                "No kernel headers for older kernels in [6.4, 6.12) found under "
                "/lib/modules/*/build or /usr/src/linux-headers-*"
            )

        for ver, header_dir in older_headers:
            with self.subTest(kernel_version=ver, header_dir=header_dir):
                build_res = subprocess.run(
                    ["make", "-C", header_dir, f"M={REPO_ROOT}", "modules"],
                    capture_output=True,
                    text=True,
                    cwd=REPO_ROOT,
                )
                self.assertEqual(
                    build_res.returncode,
                    0,
                    f"Compile-only build failed for older kernel {ver} at {header_dir}:\n"
                    f"STDOUT:\n{build_res.stdout}\nSTDERR:\n{build_res.stderr}",
                )

                ko_file = os.path.join(REPO_ROOT, "btmtk.ko")
                self.assertTrue(
                    os.path.isfile(ko_file),
                    f"btmtk.ko was not produced for {header_dir}",
                )

                clean_res = subprocess.run(
                    ["make", "-C", header_dir, f"M={REPO_ROOT}", "clean"],
                    capture_output=True,
                    text=True,
                    cwd=REPO_ROOT,
                )
                self.assertEqual(
                    clean_res.returncode,
                    0,
                    f"Clean failed for {header_dir}:\n{clean_res.stderr}",
                )


if __name__ == "__main__":
    unittest.main()
