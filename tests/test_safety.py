#!/usr/bin/env python3
"""Automated *non-invasive* regression tests for apt-maintenance.

Run: python3 -B tests/test_safety.py
No sudo, package modifications, network access or live maintenance are used.
Tests run the original CLI and separately execute disposable, instrumented
copies with fake APT/Bubblewrap/sudo and temporary fixture files. The test
harness itself writes only its own temporary directory and optional output.
Actual namespace isolation, real APT compatibility and host-wide filesystem
integrity require separate integration testing on a snapshot-backed VM.
"""
import errno
import hashlib
import os
import pathlib
import pty
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "system_maintenance.sh"
SOURCE = SCRIPT.read_text(encoding="utf-8")
BASH = "/bin/bash"
EMPTY = "0 upgraded, 0 newly installed, 0 to remove and 0 not upgraded."
UPDATED = "1 upgraded, 0 newly installed, 0 to remove and 0 not upgraded."
CLEAR = b"\x1b[2J\x1b[H"

def safe_env(**extra):
    env = dict(os.environ)
    for key in ("BASH_ENV", "ENV", "APT_CONFIG", "SHELLOPTS", "BASHOPTS"):
        env.pop(key, None)
    env.update(TERM="xterm", NO_COLOR="1", LC_ALL="C")
    env.update(extra)
    return env


def capture_snapshot(root):
    """Record every entry, contents, mode and mtime; intentionally ignore atime."""
    result = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        if path.is_symlink():
            data = ("symlink", os.readlink(path))
        elif path.is_file():
            data = ("file", hashlib.sha256(path.read_bytes()).hexdigest())
        else:
            data = ("directory", "")
        result[str(path.relative_to(root))] = (
            data, stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid,
            info.st_size, info.st_mtime_ns,
        )
    return result


def run_pipe(path, args=(), *, env=None, input_text=""):
    return subprocess.run(
        [BASH, str(path), *args], input=input_text, text=True,
        capture_output=True, timeout=12, env=env or safe_env(),
    )


def run_pty(path, responses=(), *, env=None, args=(), signal_on_prompt=False):
    """Wait for each actual confirmation prompt before replying."""
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [BASH, str(path), *args], stdin=slave, stdout=slave, stderr=slave,
        start_new_session=True, env=env or safe_env(), close_fds=True,
    )
    os.close(slave)
    output = bytearray()
    prompts = 0
    deadline = time.monotonic() + 15
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    chunk = os.read(master, 65536)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        break
                    raise
                if not chunk:
                    break
                output.extend(chunk)
                seen = output.count(b"[y/N]:")
                while prompts < seen:
                    if signal_on_prompt:
                        os.killpg(process.pid, signal.SIGINT)
                    elif prompts < len(responses):
                        os.write(master, responses[prompts].encode())
                    else:
                        raise AssertionError("Unexpected additional confirmation prompt")
                    prompts += 1
            if process.poll() is not None and not ready:
                break
        else:
            raise AssertionError("PTY test timed out")
        return process.wait(timeout=3), bytes(output), prompts
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=3)
        os.close(master)


# Separate instrumentation; the production source has no test switch and no
# dependency on these overrides. The fixture's fake executables must *never*
# invoke the real sudo, apt-get or bwrap.
FAKE_BWRAP = r"""
import os, pathlib, sys
args = sys.argv[1:]
trace = pathlib.Path(os.environ["TEST_TRACE"])
with trace.open("a") as out:
    out.write("SIM " + " ".join(args[args.index("--simulate")+1:][-2:]) + "\n")
required = [
    "--unshare-user", "--unshare-net", "--unshare-pid", "--unshare-ipc",
    "--unshare-uts", "--disable-userns", "--cap-drop", "ALL", "--clearenv",
    "--die-with-parent", "--new-session", "--remount-ro", "--simulate",
    "Debug::NoLocking=true", "Dir::Cache::pkgcache=", "Dir::Cache::srcpkgcache=",
]
if any(x not in args for x in required) or "--bind" in args or "--share-net" in args:
    print("Test harness: unsafe simulation arguments", file=sys.stderr)
    sys.exit(98)
if "--dev-bind" in args or "--not-a-security-boundary" in args:
    sys.exit(98)
if args[args.index("--remount-ro") + 1] != "/" or args[args.index("--cap-drop") + 1] != "ALL":
    sys.exit(98)
separator = args.index("--")
if args.index("--simulate") < separator or not args[separator + 1].endswith("/bin/apt-get"):
    sys.exit(98)
if os.environ.get("SIM_MODE") == "namespace_fail":
    print("bwrap: namespace unavailable", file=sys.stderr)
    sys.exit(1)
if os.environ.get("SIM_MODE") == "warning":
    print("W: Unable to read package index")
if os.environ.get("SIM_MODE") == "bad_summary":
    print("Unrecognised APT output")
    sys.exit(0)
if os.environ.get("SIM_MODE") == "summary_only":
    print("1 upgraded, 1 newly installed, 1 to remove and 0 not upgraded.")
    sys.exit(0)
if os.environ.get("SIM_MODE") == "modern_summary_only":
    print("Summary:\n  Upgrading: 1, Installing: 0, Removing: 0, Not Upgrading: 0")
    sys.exit(0)
if os.environ.get("SIM_MODE") == "incomplete_records":
    print("Inst alpha [1] (2 fixture)")
    print("1 upgraded, 1 newly installed, 1 to remove and 0 not upgraded.")
    sys.exit(0)
if os.environ.get("SIM_MODE") == "duplicate_records":
    print("Inst alpha [1] (2 fixture)")
    print("Inst alpha [1] (2 fixture)")
    print("2 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.")
    sys.exit(0)
cmd = args[-1] if args[-1] == "dist-upgrade" else "autoremove" if args[-1] == "--purge" else "needrestart"
events = trace.read_text()
mode = os.environ.get("SIM_MODE", "")
if cmd == "autoremove" and mode == "autoremove_fail":
    sys.exit(1)
if cmd == "needrestart" and mode == "needrestart_fail":
    sys.exit(1)
if cmd == "dist-upgrade":
    changed = mode == "changed_after_update" and "LIVE -o APT::Update::Error-Mode=any update" in events
    pending = mode == "pending_after_upgrade"
    if (changed and "LIVE dist-upgrade" not in events) or pending:
        print("Inst demo [1] (2 fixture)")
        print("Conf demo (2 fixture)")
        print("1 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.")
        sys.exit(0)
if cmd == "autoremove" and mode == "changed_autoremove" and "LIVE autoremove --purge" not in events:
    pkg = "new-candidate" if "LIVE dist-upgrade" in events else "old-candidate"
    print("Purg " + pkg + " [1]")
    print("0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.")
    sys.exit(0)
if cmd == "needrestart" and mode == "install_needrestart" and "LIVE install needrestart" not in events:
    print("Inst needrestart (1 fixture)")
    print("Conf needrestart (1 fixture)")
    print("0 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.")
    sys.exit(0)
if mode == "modern_summary":
    print("Summary:\n  Upgrading: 0, Installing: 0, Removing: 0, Not Upgrading: 0")
else:
    print("0 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.")
"""

FAKE_SUDO = r"""
import os, pathlib, sys
with pathlib.Path(os.environ["TEST_TRACE"]).open("a") as out:
    out.write("SUDO " + " ".join(sys.argv[1:]) + "\n")
if sys.argv[1:] != ["-v"]:
    print("Unexpected sudo command intercepted", file=sys.stderr)
    sys.exit(99)
sys.exit(int(os.environ.get("SUDO_RC", "0")))
"""

OVERRIDES = r'''
# Test-only fixture adapters. All operations that could mutate the operating
# system terminate here, never in their real production implementations.
command() {
    if [[ $* == '-v needrestart' ]]; then
        [[ ${TEST_NEED_INSTALLED:-0} == 1 ]] && printf '%s\n' '/fake/needrestart'
        return $?
    fi
    builtin command "$@"
}
stat() {
    if [[ ${TEST_TRUSTED_LOGDIR:-0} == 1 && $* == *"$LOG_DIR" ]]; then
        printf '0 750\n'
    else
        builtin command stat "$@"
    fi
}
df() {
    if [[ ${TEST_LOW_DISK:-0} == 1 ]]; then
        printf 'Filesystem 1024-blocks Used Available Capacity Mounted\nfixture 1024 999 25 99%% /\n'
    else
        printf 'Filesystem 1024-blocks Used Available Capacity Mounted\nfixture 5000000 1000000 4000000 20%% /\n'
    fi
}
# The real priv() is separately tested in ASSESSMENT mode. Never perform a
# real privileged operation in this instrumented full-workflow test.
priv() { printf 'UNEXPECTED_PRIV %s\n' "$*" >> "$TEST_TRACE"; return 99; }
begin_logging() {
    [[ $PHASE == APPLY ]] || return 125
    printf 'LOG_BEGIN\n' >> "$TEST_TRACE"
    [[ ${TEST_LOG_FAIL:-0} != 1 ]]
}
apt_live() {
    [[ $PHASE == APPLY ]] || return 125
    printf 'LIVE %s\n' "$*" >> "$TEST_TRACE"
    [[ ${TEST_LIVE_FAIL:-} != "$*" ]]
}
run_logged() {
    printf 'UNEXPECTED_RUN_LOGGED %s\n' "$*" >> "$TEST_TRACE"
    return 99
}
'''


class Fixture:
    def __init__(self, root):
        self.root = root
        self.fs = root / "fs"
        self.fs.mkdir()
        self.trace = root / "trace.txt"
        self.trace.write_text("")
        self.script = root / "instrumented.sh"
        executables = root / "bin"
        executables.mkdir()
        for name, code in (("bwrap", FAKE_BWRAP), ("sudo", FAKE_SUDO)):
            path = executables / name
            path.write_text("#!" + sys.executable + "\n" + code)
            path.chmod(0o700)
        fake_apt = executables / "apt-get"
        fake_apt.write_text("#!/bin/sh\n# Never invoke a real package manager.\nexit 99\n")
        fake_apt.chmod(0o700)

        # Map *only* literal paths in a disposable copy. No host writes.
        # Keep fake sandbox path arguments self-contained.
        mapping = {
            "/var/lib/dpkg": self.fs / "var/lib/dpkg",
            "/var/lib/apt": self.fs / "var/lib/apt",
            "/etc/apt": self.fs / "etc/apt",
            "/var/cache/apt": self.fs / "var/cache/apt",
            "/var/log/apt-maintenance": self.fs / "var/log/apt-maintenance",
            "/etc/logrotate.d": self.fs / "etc/logrotate.d",
            "/etc/needrestart": self.fs / "etc/needrestart",
            "/var/run/reboot-required": self.fs / "run/reboot-required",
            "/run/reboot-required": self.fs / "run/reboot-required",
            "/boot/vmlinuz-": self.fs / "boot/vmlinuz-",
            "/usr/bin/apt-get": fake_apt,
            "/usr/bin/bwrap": executables / "bwrap",
            "/usr/bin/sudo": executables / "sudo",
            "/usr/sbin/needrestart": executables / "needrestart",
        }
        # One-pass replacement avoids substituting an already-mapped string.
        pattern = re.compile("|".join(re.escape(k) for k in sorted(mapping, key=len, reverse=True)))
        patched = pattern.sub(lambda match: str(mapping[match.group()]), SOURCE)
        suffix = "\nmain\nexit $?\n"
        if not patched.endswith(suffix):
            raise AssertionError("Production entry point changed; review fixture instrumentation.")
        self.script.write_text(patched[:-len(suffix)] + "\n" + OVERRIDES + suffix)

        self.put("var/lib/dpkg/status", "Package: base\nStatus: install ok installed\nVersion: 1\n\n")
        self.put("var/lib/apt/lists/fixture_Packages", "Package: base\nVersion: 1\n")
        self.put("etc/apt/sources.list", "deb https://example.invalid stable main\n")
        self.put("etc/needrestart/needrestart.conf", "$nrconf{restart} = 'i';\n")
        self.put("var/cache/apt/archives/retained.deb", "fixture not a package\n")
        (self.fs / "etc/logrotate.d").mkdir(parents=True)
        (self.fs / "var/log").mkdir(parents=True)

    def put(self, relative, data):
        path = self.fs / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
        return path

    def env(self, **params):
        return safe_env(TEST_TRACE=str(self.trace), **params)

    def events(self):
        return self.trace.read_text().splitlines()

    def assert_no_live(self, test):
        test.assertFalse(any(e.startswith(("LIVE ", "SUDO ", "LOG_BEGIN", "UNEXPECTED")) for e in self.events()), self.events())

    def pipe(self, **params):
        return run_pipe(self.script, env=self.env(**params))

    def tty(self, responses=(), **params):
        return run_pty(self.script, responses, env=self.env(**params))


class OriginalCLITests(unittest.TestCase):
    def test_syntax(self):
        result = subprocess.run([BASH, "-n", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_version(self):
        result = run_pipe(SCRIPT, ("--version",))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "apt-maintenance 1.2.0")

    def test_help(self):
        result = run_pipe(SCRIPT, ("--help",))
        self.assertEqual(result.returncode, 0)
        self.assertIn("always runs before maintenance", result.stdout)

    def test_invalid_argument_never_enables_apply(self):
        for args in (("--apply",), ("--dry-run",), ("--help", "--version"), ("--unknown",)):
            with self.subTest(args=args):
                result = run_pipe(SCRIPT, args)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("Authorised maintenance", result.stdout)

    def test_clear_screen_tty_only(self):
        rc, output, _ = run_pty(SCRIPT, args=("--version",))
        self.assertEqual(rc, 0)
        self.assertTrue(output.startswith(CLEAR), output)
        self.assertNotIn("\x1b", run_pipe(SCRIPT, ("--version",)).stdout)

    def test_real_preflight_noninteractive_never_authorises(self):
        # Read-only real-host check. No input can authorise because stdin is a
        # pipe; missing preconditions may cause exit 3 instead of exit 0.
        result = run_pipe(SCRIPT, input_text="yes\n")
        self.assertIn(result.returncode, (0, 3), result.stdout + result.stderr)
        self.assertNotIn("\nAuthorised maintenance\n", result.stdout)


class SafetyFixtureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="apt-maintenance-test-")
        self.addCleanup(self.tmp.cleanup)
        self.f = Fixture(pathlib.Path(self.tmp.name))

    def assertDeclinePreserves(self, answer):
        before = capture_snapshot(self.f.fs)
        rc, out, prompts = self.f.tty((answer,))
        self.assertEqual(rc, 0, out.decode(errors="replace"))
        self.assertEqual(prompts, 1)
        self.assertIn(b"Exited without applying", out)
        self.f.assert_no_live(self)
        self.assertEqual(before, capture_snapshot(self.f.fs))

    def test_decline_no(self):
        self.assertDeclinePreserves("n\n")

    def test_default_enter(self):
        self.assertDeclinePreserves("\n")

    def test_invalid_confirmation(self):
        self.assertDeclinePreserves("absolutely\n")

    def test_eof(self):
        self.assertDeclinePreserves("\x04")

    def test_piped_yes_is_not_authorisation(self):
        before = capture_snapshot(self.f.fs)
        result = run_pipe(self.f.script, env=self.f.env(), input_text="yes\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Interactive terminal required", result.stdout)
        self.f.assert_no_live(self)
        self.assertEqual(before, capture_snapshot(self.f.fs))

    def test_interrupt_before_authorisation(self):
        before = capture_snapshot(self.f.fs)
        rc, out, _ = run_pty(self.f.script, env=self.f.env(), signal_on_prompt=True)
        self.assertEqual(rc, 130, out.decode(errors="replace"))
        self.assertIn(b"No maintenance actions were authorised", out)
        self.f.assert_no_live(self)
        self.assertEqual(before, capture_snapshot(self.f.fs))

    def test_existing_configuration_remains_unchanged(self):
        self.f.put("etc/logrotate.d/apt-maintenance", "custom rotation\n")
        log = self.f.put("var/log/apt-maintenance/existing.log", "existing log\n")
        log.parent.chmod(0o750)
        before = capture_snapshot(self.f.fs)
        rc, out, _ = self.f.tty(("n\n",), TEST_TRUSTED_LOGDIR="1")
        self.assertEqual(rc, 0, out.decode(errors="replace"))
        self.assertIn(b"Existing logrotate policy", out)
        self.f.assert_no_live(self)
        self.assertEqual(before, capture_snapshot(self.f.fs))

    def test_missing_package_lists_blocks(self):
        (self.f.fs / "var/lib/apt/lists/fixture_Packages").unlink()
        before = capture_snapshot(self.f.fs)
        result = self.f.pipe()
        self.assertEqual(result.returncode, 3)
        self.assertIn("No readable local package indices", result.stdout)
        self.assertFalse(self.f.events())
        self.assertEqual(before, capture_snapshot(self.f.fs))

    def test_missing_dpkg_database_blocks(self):
        (self.f.fs / "var/lib/dpkg/status").unlink()
        result = self.f.pipe()
        self.assertEqual(result.returncode, 3)
        self.assertIn("DPKG status database is unavailable", result.stdout)
        self.assertFalse(self.f.events())

    def test_missing_apt_blocks(self):
        (self.f.root / "bin/apt-get").unlink()
        result = self.f.pipe()
        self.assertEqual(result.returncode, 3)
        self.assertIn("APT is not available", result.stdout)
        self.assertFalse(self.f.events())

    def test_missing_bubblewrap_blocks_without_dependency_installation(self):
        (self.f.root / "bin/bwrap").unlink()
        result = self.f.pipe()
        self.assertEqual(result.returncode, 3)
        self.assertIn("Bubblewrap is not installed", result.stdout)
        self.assertFalse(self.f.events())

    def test_no_repository_sources_blocks(self):
        (self.f.fs / "etc/apt/sources.list").unlink()
        result = self.f.pipe()
        self.assertEqual(result.returncode, 3)
        self.assertIn("No conventional APT source configuration", result.stdout)
        self.assertFalse(self.f.events())

    def test_broken_dpkg_blocks(self):
        self.f.put("var/lib/dpkg/status", "Package: incomplete\nStatus: install reinstreq half-configured\n")
        result = self.f.pipe()
        self.assertEqual(result.returncode, 3)
        self.assertIn("Incomplete or broken DPKG states", result.stdout)
        self.assertFalse(self.f.events())

    def test_held_packages_reported(self):
        self.f.put("var/lib/dpkg/status", "Package: held-demo\nStatus: hold ok installed\n")
        result = self.f.pipe()
        self.assertEqual(result.returncode, 0)
        self.assertIn("held-demo", result.stdout)
        self.f.assert_no_live(self)

    def test_low_disk_blocks(self):
        result = self.f.pipe(TEST_LOW_DISK="1")
        self.assertEqual(result.returncode, 3)
        self.assertIn("At least 1 GiB", result.stdout)
        self.assertFalse(self.f.events())

    def test_symlink_log_directory_blocks(self):
        (self.f.fs / "var/log/apt-maintenance").symlink_to(self.f.fs / "etc")
        result = self.f.pipe()
        self.assertEqual(result.returncode, 3)
        self.assertIn("Unsafe log directory path", result.stdout)
        self.f.assert_no_live(self)

    def test_symlink_logrotate_blocks(self):
        (self.f.fs / "etc/logrotate.d/apt-maintenance").symlink_to(self.f.fs / "etc/apt/sources.list")
        result = self.f.pipe()
        self.assertEqual(result.returncode, 3)
        self.assertIn("Unsafe logrotate policy path", result.stdout)
        self.f.assert_no_live(self)

    def test_namespace_failure_never_falls_back(self):
        before = capture_snapshot(self.f.fs)
        result = self.f.pipe(SIM_MODE="namespace_fail")
        self.assertEqual(result.returncode, 3)
        self.assertIn("No unsandboxed APT simulation", result.stdout)
        self.f.assert_no_live(self)
        self.assertEqual(before, capture_snapshot(self.f.fs))

    def test_apt_warning_blocks(self):
        result = self.f.pipe(SIM_MODE="warning")
        self.assertEqual(result.returncode, 3)
        self.assertIn("APT reported a warning or error", result.stdout)
        self.f.assert_no_live(self)

    def test_unknown_output_blocks(self):
        result = self.f.pipe(SIM_MODE="bad_summary")
        self.assertEqual(result.returncode, 3)
        self.assertIn("did not return the expected package summary", result.stdout)
        self.f.assert_no_live(self)

    def test_positive_package_summary_without_action_records_blocks(self):
        for mode in ("summary_only", "modern_summary_only", "incomplete_records", "duplicate_records"):
            with self.subTest(mode=mode):
                result = self.f.pipe(SIM_MODE=mode)
                self.assertEqual(result.returncode, 3, result.stdout)
                self.assertIn("complete package action list", result.stdout)
                self.f.assert_no_live(self)

    def test_modern_apt_summary_supported(self):
        result = self.f.pipe(SIM_MODE="modern_summary")
        self.assertEqual(result.returncode, 0)
        self.assertIn("Upgrading: 0", result.stdout)
        self.f.assert_no_live(self)

    def test_autoremove_simulation_failure_blocks(self):
        result = self.f.pipe(SIM_MODE="autoremove_fail")
        self.assertEqual(result.returncode, 3)
        self.assertIn("Autoremove could not be simulated safely", result.stdout)
        self.f.assert_no_live(self)

    def test_needrestart_missing_does_not_install_during_assessment(self):
        result = self.f.pipe(SIM_MODE="install_needrestart")
        self.assertEqual(result.returncode, 0)
        self.assertIn("Inst needrestart", result.stdout)
        self.f.assert_no_live(self)

    def test_needrestart_optional_failure_skips(self):
        result = self.f.pipe(SIM_MODE="needrestart_fail")
        self.assertEqual(result.returncode, 0)
        self.assertIn("it will not be installed", result.stdout)
        self.f.assert_no_live(self)

    def test_needrestart_installed_skips_install_simulation(self):
        result = self.f.pipe(TEST_NEED_INSTALLED="1")
        self.assertEqual(result.returncode, 0)
        self.assertIn("needrestart is installed", result.stdout)
        self.assertFalse(any("install needrestart" in e for e in self.f.events()))
        self.f.assert_no_live(self)

    def test_approved_workflow_order_is_mocked(self):
        before = capture_snapshot(self.f.fs)
        rc, out, prompts = self.f.tty(("y\n",), TEST_NEED_INSTALLED="1")
        self.assertEqual(rc, 0, out.decode(errors="replace"))
        self.assertEqual(prompts, 1)
        events = self.f.events()
        live = [e for e in events if e.startswith("LIVE ")]
        self.assertEqual(live, [
            "LIVE -o APT::Update::Error-Mode=any update",
            "LIVE dist-upgrade",
            "LIVE autoremove --purge",
            "LIVE clean",
        ])
        self.assertLess(events.index("LOG_BEGIN"), events.index(live[0]))
        if os.geteuid() != 0:
            self.assertLess(events.index("SUDO -v"), events.index("LOG_BEGIN"))
        self.assertEqual(before, capture_snapshot(self.f.fs))

    @unittest.skipIf(os.geteuid() == 0, "sudo denial scenario requires runner not already root")
    def test_sudo_denied_stops_without_logs(self):
        rc, out, _ = self.f.tty(("y\n",), SUDO_RC="1")
        self.assertEqual(rc, 1, out.decode(errors="replace"))
        self.assertIn(b"Administrative authorisation failed", out)
        self.assertIn("SUDO -v", self.f.events())
        self.assertNotIn("LOG_BEGIN", self.f.events())
        self.assertFalse(any(e.startswith("LIVE ") for e in self.f.events()))

    def test_logging_failure_stops_before_refresh(self):
        rc, out, _ = self.f.tty(("y\n",), TEST_LOG_FAIL="1")
        self.assertEqual(rc, 1, out.decode(errors="replace"))
        self.assertIn("LOG_BEGIN", self.f.events())
        self.assertFalse(any(e.startswith("LIVE ") for e in self.f.events()))

    def test_refresh_failure_stops_no_repair(self):
        rc, out, _ = self.f.tty(("y\n",), TEST_LIVE_FAIL="-o APT::Update::Error-Mode=any update")
        self.assertEqual(rc, 1, out.decode(errors="replace"))
        self.assertEqual([e for e in self.f.events() if e.startswith("LIVE ")], ["LIVE -o APT::Update::Error-Mode=any update"])

    def test_upgrade_failure_stops_before_autoremove(self):
        rc, out, _ = self.f.tty(("y\n",), TEST_LIVE_FAIL="dist-upgrade", TEST_NEED_INSTALLED="1")
        self.assertEqual(rc, 1, out.decode(errors="replace"))
        self.assertIn("LIVE dist-upgrade", self.f.events())
        self.assertNotIn("LIVE autoremove --purge", self.f.events())

    def test_autoremove_failure_stops_before_clean(self):
        rc, out, _ = self.f.tty(("y\n",), TEST_LIVE_FAIL="autoremove --purge", TEST_NEED_INSTALLED="1")
        self.assertEqual(rc, 1, out.decode(errors="replace"))
        self.assertIn("LIVE autoremove --purge", self.f.events())
        self.assertNotIn("LIVE clean", self.f.events())

    def test_needrestart_install_only_after_approval_mocked(self):
        rc, out, prompts = self.f.tty(("y\n",), SIM_MODE="install_needrestart")
        self.assertEqual(rc, 0, out.decode(errors="replace"))
        self.assertEqual(prompts, 1)
        events = self.f.events()
        self.assertLess(events.index("LOG_BEGIN"), events.index("LIVE install needrestart"))
        self.assertLess(events.index("LIVE dist-upgrade"), events.index("LIVE install needrestart"))
        self.assertLess(events.index("LIVE install needrestart"), events.index("LIVE autoremove --purge"))

    def test_changed_upgrade_requires_second_approval_and_decline_stops(self):
        rc, out, prompts = self.f.tty(("y\n", "n\n"), SIM_MODE="changed_after_update")
        self.assertEqual(rc, 2, out.decode(errors="replace"))
        self.assertEqual(prompts, 2)
        self.assertIn(b"Revised plan declined", out)
        self.assertEqual([e for e in self.f.events() if e.startswith("LIVE ")], ["LIVE -o APT::Update::Error-Mode=any update"])

    def test_changed_upgrade_approval_continues_mocked(self):
        rc, out, prompts = self.f.tty(("yes\n", "yes\n"), SIM_MODE="changed_after_update", TEST_NEED_INSTALLED="1")
        self.assertEqual(rc, 0, out.decode(errors="replace"))
        self.assertEqual(prompts, 2)
        self.assertIn("LIVE dist-upgrade", self.f.events())

    def test_changed_autoremove_decline_stops_before_removal(self):
        rc, out, prompts = self.f.tty(("y\n", "n\n"), SIM_MODE="changed_autoremove", TEST_NEED_INSTALLED="1")
        self.assertEqual(rc, 2, out.decode(errors="replace"))
        self.assertEqual(prompts, 2)
        self.assertIn(b"new-candidate", out)
        self.assertNotIn("LIVE autoremove --purge", self.f.events())
        self.assertNotIn("LIVE clean", self.f.events())

    def test_pending_actions_after_apt_success_stop_later_operations(self):
        rc, out, _ = self.f.tty(("y\n",), SIM_MODE="pending_after_upgrade", TEST_NEED_INSTALLED="1")
        self.assertEqual(rc, 1, out.decode(errors="replace"))
        self.assertIn(b"Package actions remain", out)
        self.assertIn("LIVE dist-upgrade", self.f.events())
        self.assertNotIn("LIVE autoremove --purge", self.f.events())
        self.assertNotIn("LIVE clean", self.f.events())


class FunctionSafetyTests(unittest.TestCase):
    def run_functions(self, body):
        # Strip only the exact entry point; no production execution or edits.
        suffix = "\nmain\nexit $?\n"
        self.assertTrue(SOURCE.endswith(suffix))
        with tempfile.TemporaryDirectory(prefix="apt-maintenance-functions-") as directory:
            fixture = Fixture(pathlib.Path(directory))
            mapped = fixture.script.read_text()
            original_functions, separator, _ = mapped.partition("\n" + OVERRIDES)
            self.assertTrue(separator)
            output = subprocess.run([BASH, "-c", original_functions + "\n" + body],
                                    text=True, capture_output=True, env=fixture.env(), timeout=10)
        self.assertEqual(output.returncode, 0, output.stdout + output.stderr)

    def test_real_privilege_and_mutation_guards(self):
        self.run_functions(r'''
# The attempted command would print an error if executed; never mutate.
priv /usr/bin/printf 'UNEXPECTED\n'; [[ $? == 125 ]] || exit 10
begin_logging; [[ $? == 125 ]] || exit 11
run_logged /usr/bin/printf 'UNEXPECTED\n'; [[ $? == 125 ]] || exit 12
apt_live dist-upgrade; [[ $? == 125 ]] || exit 13
''')

    def test_plan_key_detects_changes_even_when_counts_match(self):
        self.run_functions(r'''
a=$'Inst alpha [1] (2 fixture)\n1 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.'
b=$'Inst alpha [1] (3 fixture)\n1 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.'
[[ $(plan_key "$a") != "$(plan_key "$b")" ]] || exit 10
a=$'Purg alpha [1]\n0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.'
b=$'Purg beta [1]\n0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.'
[[ $(plan_key "$a") != "$(plan_key "$b")" ]] || exit 11
''')

    def test_large_plan_can_be_reported_without_here_string(self):
        self.run_functions(r'''
large=
for ((i=0;i<5000;i++)); do large+="Inst demo$i (1 fixture)"$'\n'; done
show_plan 'Large plan' "$large" >/dev/null || exit 10
''')


if __name__ == "__main__":
    unittest.main(verbosity=2)
