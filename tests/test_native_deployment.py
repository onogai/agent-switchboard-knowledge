import json
import tempfile
import unittest
from pathlib import Path

import deploy


class NativeDeploymentTests(unittest.TestCase):
    def test_model_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            self.assertEqual(deploy.DEFAULT_MODEL, deploy.model_setting(state))
            config = state / "settings.json"
            config.write_text(json.dumps({"semantic_model": "off"}))
            config.chmod(0o600)
            self.assertEqual("off", deploy.model_setting(state))
            config.write_text(json.dumps({"semantic_model": "unexpected"}))
            with self.assertRaises(ValueError):
                deploy.model_setting(state)
