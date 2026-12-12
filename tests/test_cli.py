import json
import unittest
from unittest.mock import patch

from tunnelbox import cli


class GpuTests(unittest.TestCase):
    def test_available_offers_precede_cheaper_unavailable_ones(self):
        offers = cli.offers([
            {"gpuId": "cheap", "memoryInGb": 24, "securePricePerHr": .2, "secureAvailable": False},
            {"gpuId": "ready", "memoryInGb": 24, "securePricePerHr": .3, "secureAvailable": True},
        ], 20)
        self.assertEqual("ready", offers[0][2]["gpuId"])


class CommandTests(unittest.TestCase):
    @patch("tunnelbox.cli.run_json")
    def test_endpoint_reads_the_pod_ssh_block(self, run_json):
        run_json.return_value = {"ssh": {"ip": "203.0.113.1", "port": 2222}}
        self.assertEqual(("203.0.113.1", 2222), cli.endpoint("pod-id"))
        run_json.assert_called_once_with(["runpodctl", "pod", "get", "pod-id", "--output", "json"])

    def test_generated_pod_name_is_safe_and_unique_per_process(self):
        self.assertRegex(cli.pod_name(), r"^tunnelbox-\d{14}-\d+$")

    @patch("tunnelbox.cli.run")
    def test_run_json_rejects_non_json(self, run):
        run.return_value.stdout = "not json"
        with self.assertRaises(SystemExit):
            cli.run_json(["runpodctl", "pod", "get", "id", "--output", "json"])

    def test_model_validation_rejects_shell_syntax(self):
        with self.assertRaises(SystemExit):
            cli.check_model("model;rm")

    def test_parser_has_minimal_commands(self):
        parser = cli.parser()
        for command in ("gpus", "up", "connect", "status", "down"):
            args = [command, "x"] if command == "gpus" else [command, "x", "--gpu", "gpu"] if command == "up" else [command]
            self.assertEqual(command, parser.parse_args(args).command)


if __name__ == "__main__":
    unittest.main()
