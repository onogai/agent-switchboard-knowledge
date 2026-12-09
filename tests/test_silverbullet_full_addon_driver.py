"""No-Docker safety tests for the native SilverBullet E2E driver."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import silverbullet_full_addon_compose_e2e as e2e


class FullAddonE2EDriverTests(unittest.TestCase):
    def test_refuses_to_run_without_disposable_test_confirmation(self):
        with patch.object(e2e, "docker") as docker, self.assertRaises(SystemExit) as error:
            e2e.main([])
        self.assertEqual(error.exception.code, 2)
        docker.assert_not_called()

    def test_bootstrap_failure_extracts_only_allowlisted_phase(self):
        import subprocess
        unsafe = "WARNING secret_password=DO_NOT_SHOW\\n"
        safe = "SilverBullet bootstrap phase: admin-login\\n"
        failed = "SilverBullet bootstrap failed at configure-agent-permissions: KnowledgeError\\n"
        result = subprocess.CompletedProcess(
            args=["docker", "logs"], returncode=0, stdout=unsafe + safe + failed,
            stderr="token=DO_NOT_SHOW",
        )
        with patch.object(e2e.subprocess, "run", return_value=result):
            msg = e2e._bootstrap_failure("disposable-container")
        self.assertIn("configure-agent-permissions", msg)
        self.assertNotIn("DO_NOT_SHOW", msg)

    def test_compose_failure_classification_never_echoes_daemon_stderr(self):
        import subprocess
        failed = subprocess.CompletedProcess(
            args=["docker", "compose"], returncode=1,
            stdout="INTERNAL_SECRET_DO_NOT_ECHO",
            stderr="Error: dependency failed to start; secret=INTERNAL_SECRET_DO_NOT_ECHO",
        )
        with patch.object(e2e.subprocess, "run", return_value=failed):
            with self.assertRaises(e2e.AcceptanceError) as error:
                e2e.command("docker", "compose", "up")
        self.assertIn("Compose dependency could not start", str(error.exception))
        self.assertNotIn("INTERNAL_SECRET_DO_NOT_ECHO", str(error.exception))

    def test_mcp_acceptance_diagnostic_is_specific_but_private(self):
        import subprocess
        failed = subprocess.CompletedProcess(
            args=["docker", "exec", "-i"], returncode=2,
            stdout="PRIVATE_PAGE_CONTENT\nE2E_ACCEPT_FAIL:resolve-feedback:ValueError\n",
            stderr="PRIVATE_TOKEN_DO_NOT_SHOW",
        )
        with patch.object(e2e.subprocess, "run", return_value=failed):
            with self.assertRaises(e2e.AcceptanceError) as err:
                e2e.command("docker", "exec", "-i", "disposable-container", "python", "-")
        self.assertIn("MCP acceptance failed at resolve-feedback: ValueError",
                      str(err.exception))
        self.assertNotIn("PRIVATE_PAGE_CONTENT", str(err.exception))
        self.assertNotIn("PRIVATE_TOKEN", str(err.exception))

    def test_mcp_acceptance_diagnostic_ignores_unknown_marker(self):
        import subprocess
        failed = subprocess.CompletedProcess(
            args=["docker", "exec", "-i"], returncode=2,
            stdout="E2E_ACCEPT_FAIL:invalid-phase:Exception\n",
            stderr="secret",
        )
        with patch.object(e2e.subprocess, "run", return_value=failed):
            with self.assertRaises(e2e.AcceptanceError) as err:
                e2e.command("docker", "exec", "-i", "disposable-container", "python", "-")
        self.assertNotIn("invalid-phase", str(err.exception))

    def test_bootstrap_failure_extracts_allowlisted_reason_without_raw_logs(self):
        import subprocess
        safe = ("SilverBullet bootstrap phase: admin-login\n"
                "SilverBullet bootstrap failed at admin-login: "
                "KnowledgeError [admin-login-refused]\n")
        raw = "private-password=WONT_BE_PRINTED\n" + safe
        result = subprocess.CompletedProcess(
            args=["docker", "logs"], returncode=0, stdout=raw, stderr="",
        )
        with patch.object(e2e.subprocess, "run", return_value=result):
            msg = e2e._bootstrap_failure("disposable-only")
        self.assertIn("reason=admin-login-refused", msg)
        self.assertNotIn("WONT_BE_PRINTED", msg)

    def test_command_errors_never_echo_credentials(self):
        import subprocess
        failed = subprocess.CompletedProcess(
            args=["docker"], returncode=1, stdout="TEST_SECRET", stderr="TEST_SECRET"
        )
        with patch.object(e2e.subprocess, "run", return_value=failed):
            with self.assertRaises(e2e.AcceptanceError) as error:
                e2e.command("docker", "compose", "config")
        self.assertNotIn("TEST_SECRET", str(error.exception))


if __name__ == "__main__":
    unittest.main()
