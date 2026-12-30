"""Offline integration tests. Real Git and OpenSSH, no Docker or GitHub requests."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess as sp
import tempfile
import unittest
from unittest.mock import patch

import device
import receipt


REPO = "designxdevelop/example"
BASE, HEAD = "a" * 40, "b" * 40
IMAGE = "sha256:" + "c" * 64


class TemporaryKeys(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        # Ignore global Git settings, custom hooks, key agents and CI variables.
        stack.enter_context(patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        }, clear=True))
        self.key = self.root / "authorized"
        self.other = self.root / "other"
        for key in (self.key, self.other):
            sp.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
        signers = self.root / "signers"
        signers.write_text("dxd " + self.key.with_suffix(".pub").read_text())
        stack.enter_context(patch.object(receipt, "SIGNERS", signers))
        stack.enter_context(patch.object(device, "COMMITS", signers))


class Receipts(TemporaryKeys):
    def setUp(self):
        super().setUp()
        self.fields = (REPO, "ci.yml", "verify", BASE, HEAD, 12)
        self.env = {
            "GITHUB_EVENT_NAME": "push", "GITHUB_REF": receipt.MAIN,
            "GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": REPO,
            "GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/ci.yml@refs/heads/main",
            "DEVICE_BEFORE": BASE, "GITHUB_SHA": HEAD, "DEVICE_JOB": "verify",
            "DEVICE_RECEIPT": receipt.sign(self.key, *self.fields),
        }

    def test_receipt_applies_only_to_the_original_job_and_push(self):
        self.assertEqual(receipt.verify(self.env), 12)
        ref = self.env["GITHUB_WORKFLOW_REF"]
        different = "designxdevelop/different"
        for change in [
            {"GITHUB_REPOSITORY": different, "GITHUB_WORKFLOW_REF": ref.replace(REPO, different)},
            {"GITHUB_EVENT_NAME": "pull_request"}, {"GITHUB_EVENT_NAME": "workflow_dispatch"},
            {"GITHUB_REF": "refs/heads/topic"}, {"GITHUB_RUN_ATTEMPT": "2"},
            {"GITHUB_WORKFLOW_REF": ref.replace("ci.yml", "other.yml")},
            {"DEVICE_JOB": "another"}, {"GITHUB_SHA": "e" * 40}, {"DEVICE_BEFORE": "d" * 40},
            {"DEVICE_RECEIPT": receipt.sign(self.other, *self.fields)},
            {"DEVICE_RECEIPT": self.env["DEVICE_RECEIPT"].replace(".12.", ".11.")},
            {"DEVICE_RECEIPT": "not-a-receipt"},
        ]:
            with self.subTest(fields=list(change)):
                self.assertIsNone(receipt.verify({**self.env, **change}))

    def test_missing_input_falls_back(self):
        for field in self.env:
            with self.subTest(missing=field):
                partial = self.env.copy()
                del partial[field]
                self.assertIsNone(receipt.verify(partial))

    def test_expiry_and_clock_skew(self):
        created = int(self.env["DEVICE_RECEIPT"].split(".")[0])
        for age, expected in ((-61, None), (-60, 12), (1800, 12), (1801, None)):
            with self.subTest(age=age), patch("time.time", return_value=created + age):
                self.assertEqual(receipt.verify(self.env), expected)


class SignedHistory(TemporaryKeys):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        device.git("init", "--template=", "-q", "-b", "main")
        for name, value in (("user.name", "Example"), ("user.email", "test@example.invalid"),
                            ("core.hooksPath", os.devnull), ("gpg.format", "ssh")):
            device.git("config", "--local", name, value)
        self.tree = device.git("write-tree").decode().strip()
        self.base = self.commit("initial")
        device.git("update-ref", "refs/remotes/origin/main", self.base)

    def test_enrollment_preserves_other_hooks_and_their_push_input(self):
        launcher = self.root / "device launcher"
        launcher.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > device.args\ncat > device.input\n')
        launcher.chmod(0o700)
        device.git("config", "hook.other.command", "sh -c 'cat > other.input' other")
        device.git("config", "hook.other.event", "pre-push")
        # Old Git installations can still verify receipts on hosted Linux.
        try:
            device.git("hook", "list", "pre-push")
        except sp.CalledProcessError:
            self.skipTest("Git lacks configurable hooks")
        with patch.object(device, "LAUNCHER", launcher):
            self.assertFalse(device.ready_hook())
            device.save({"repo": REPO}, False)
            self.assertTrue(device.ready_hook())
            device.save({"repo": REPO}, True)
            Path("push").write_text("example input\\n")
            device.git("hook", "run", "--to-stdin=push", "pre-push", "--", "origin", "https://github.com/" + REPO)
            self.assertEqual(Path("device.args").read_text().splitlines(), ["pre-push", "origin", "https://github.com/" + REPO])
            for hook in ("device", "other"):
                self.assertEqual(Path(hook + ".input").read_text(), Path("push").read_text())
            device.disable()
            self.assertFalse(device.has_hook())
            self.assertEqual(device.git("config", "hook.other.command").strip(), b"sh -c 'cat > other.input' other")
            device.git("config", device.HOOK + ".command", "another program")
            with self.assertRaises(device.Unavailable):
                device.disable()
            self.assertEqual(device.git("config", device.HOOK + ".command").strip(), b"another program")

    def commit(self, message, *parents, key=None):
        sign = ["-c", f"user.signingkey={key}"] if key else []
        args = []
        for parent in parents:
            args.extend(["-p", parent])
        if key:
            args.append("-S")
        return device.git(*sign, "commit-tree", self.tree, *args, "-m", message).decode().strip()

    def test_only_fully_signed_linear_history_from_origin_main(self):
        first = self.commit("first", self.base, key=self.key)
        second = self.commit("second", first, key=self.key)
        branch = self.commit("branch", self.base, key=self.key)
        merge = self.commit("merge", second, branch, key=self.key)
        self.assertTrue(device.trusted(second, self.base))
        self.assertFalse(device.trusted(second, first))
        self.assertFalse(device.trusted(merge, self.base))
        self.assertFalse(device.trusted(self.base, self.base))

    def test_signed_tip_does_not_authorize_an_untrusted_parent(self):
        for key in (None, self.other):
            with self.subTest(signed=bool(key)):
                untrusted = self.commit("untrusted", self.base, key=key)
                tip = self.commit("signed", untrusted, key=self.key)
                self.assertFalse(device.trusted(tip, self.base))

    def test_push_requires_single_origin_main_update_from_the_enrolled_repo(self):
        url = f"https://github.com/{REPO}.git"
        state = {"repo": REPO, "definition": {"profile": "node22"}}
        head = self.commit("local", self.base, key=self.key)
        device.git("update-ref", receipt.MAIN, head)
        device.git("remote", "add", "origin", url)
        device.state_path().write_text(json.dumps(state))
        update = f"{receipt.MAIN} {head} {receipt.MAIN} {self.base}"
        self.assertEqual(device.target("origin", url, [update]), (state, head, self.base))
        self.assertIsNone(device.target("origin", url, [update, update]))
        self.assertIsNone(device.target("origin", url, [update.replace("main", "topic")]))
        self.assertIsNone(device.target("upstream", url, [update]))
        with self.assertRaises(device.Unavailable):
            device.target("origin", url.replace(REPO, "designxdevelop/elsewhere"), [update])
        for flag in ({"DXD_CI": "hosted"}, {"GITHUB_ACTIONS": "true"}):
            with patch.dict(os.environ, flag):
                self.assertIsNone(device.target("origin", url, [update]))


class Fallback(unittest.TestCase):
    def test_workspace_reports_only_enrolled_clones_without_changing_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("other", "enrolled"):
                (root / name / ".git").mkdir(parents=True)
            (root / "enrolled/.git/dxd-ci.json").write_text("{}")
            output = io.StringIO()
            with patch.object(sp, "run", return_value=sp.CompletedProcess([], 0, stdout="ready\n")) as run, \
                    contextlib.redirect_stdout(output):
                device.workspace_status(root)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.kwargs["cwd"], root / "enrolled")
            self.assertEqual(run.call_args.args[0][-1], "status")
            self.assertEqual(output.getvalue().split(), ["enrolled", "ready"])

    def test_push_shows_failures_and_omits_successful_build_logs(self):
        state = {"repo": REPO, "definition": {"workflow": "ci.yml", "job": "verify"}}
        for failed in (True, False):
            def check(*args, log=None):
                print("test output", file=log)
                if failed:
                    raise device.Failed("failed")
                return 1
            out = io.StringIO()
            with patch.dict(os.environ, {"DXD_CI": ""}), patch.object(device, "target", return_value=(state, HEAD, BASE)), \
                    patch.object(device, "verified", side_effect=check), patch.object(receipt, "sign") as signer, \
                    patch.object(sp, "run") as run, contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                if failed:
                    with self.assertRaises(device.Failed):
                        device.pre_push("origin", "", [])
                else:
                    device.pre_push("origin", "", [])
                self.assertEqual("test output" in out.getvalue(), failed)
                self.assertEqual(signer.called, not failed)
                self.assertEqual(run.called, not failed)

    def test_only_reviewed_dependency_sources_are_prepared(self):
        for path, content in [
            ("package-lock.json", b'{"packages":{"x":{"resolved":"https://example.invalid/tgz"}}}'),
            ("pnpm-lock.yaml", b'      tarball: https://example.invalid/pkg.tgz'),
            ("pnpm-workspace.yaml", b'registry: https://example.invalid/'),
            ("bun.lock", b'git+https://example.invalid/unapproved.git'),
            ("package.lock", b'url: "https://github.com/example/other.git"'),
        ]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                device.images.validate_inputs("node24", {path: content})
        device.images.validate_inputs("pnpm10", {"pnpm-lock.yaml": b"    deprecated: |-\n      See https://example.invalid/\n"})

    def test_failed_check_blocks_push_and_unavailable_uses_hosted(self):
        state = {"repo": REPO, "definition": {"workflow": "ci.yml", "job": "verify"}}
        with patch.object(device, "target", return_value=(state, HEAD, BASE)), \
                patch.object(device, "verified") as check, patch.object(receipt, "sign") as sign, \
                patch.object(sp, "run") as run, contextlib.redirect_stderr(io.StringIO()):
            check.side_effect = device.Failed("test failure")
            with self.assertRaises(device.Failed):
                device.pre_push("origin", "", [])
            check.side_effect = device.Unavailable("offline")
            device.pre_push("origin", "", [])
            sign.assert_not_called()
            run.assert_not_called()

    def test_offline_container_has_no_host_mounts_and_requires_confirmed_success(self):
        for status in ("exited:0", "exited:1", "running:0"):
            with self.subTest(status=status), patch.object(device.images, "available", return_value=True), \
                    patch.object(device, "pack"), patch.object(sp, "run") as run, \
                    patch.object(sp, "check_output", side_effect=["a" * 64, status]) as query:
                if status == "exited:0":
                    device.check(IMAGE, HEAD, BASE, "node22")
                else:
                    with self.assertRaises(device.Failed):
                        device.check(IMAGE, HEAD, BASE, "node22")
                create = query.call_args_list[0].args[0]
                for option in ("--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                               "--user=1000:1000", "--pull=never"):
                    self.assertIn(option, create)
                for option in create:
                    self.assertNotIn(option.split("=")[0], ("--mount", "--volume", "-v", "--privileged"))
                self.assertIn("rm", run.call_args.args[0])

    def test_start_errors_only_fall_back_when_never_started(self):
        for error, status, expected in [
            (sp.CalledProcessError(75, "start"), "exited:2026-01-01T10:00:00Z", device.Failed),
            (sp.CalledProcessError(125, "start"), "exited:2026-01-01T10:00:00Z", device.Failed),
            (sp.TimeoutExpired("start", 1800), "running:2026-01-01T10:00:00Z", device.Failed),
            (sp.CalledProcessError(1, "start"), "created:0001-01-01T00:00:00Z", device.Unavailable),
            (sp.CalledProcessError(1, "start"), "created:2026-01-01T10:00:00Z", device.Failed),
            (sp.CalledProcessError(1, "start"), OSError("cannot inspect"), device.Failed),
        ]:
            with self.subTest(error=error, status=status), \
                    patch.object(device.images, "available", return_value=True), \
                    patch.object(device, "pack"), patch.object(sp, "run", side_effect=[error, None]), \
                    patch.object(sp, "check_output", side_effect=["a" * 64, status]), \
                    self.assertRaises(expected):
                device.check(IMAGE, HEAD, BASE, "node22")
