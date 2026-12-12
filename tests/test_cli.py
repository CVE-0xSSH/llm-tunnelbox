import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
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


def _gguf_bytes(metadata):
    """Build a minimal valid GGUF header (magic, version, 0 tensors, then the given KV pairs)."""
    import struct

    def encoded(value):
        if isinstance(value, str):
            data = value.encode("utf-8")
            return struct.pack("<Q", len(data)) + data, 8
        return struct.pack("<I", value), 4

    body = b""
    for key, value in metadata.items():
        key_bytes = key.encode("utf-8")
        body += struct.pack("<Q", len(key_bytes)) + key_bytes
        body += struct.pack("<I", 4) + struct.pack("<i", value)  # always INT32 (type 5) for these tests
    header = b"GGUF" + struct.pack("<I", 3) + struct.pack("<Q", 0) + struct.pack("<Q", len(metadata))
    return header + body


class GgufMetadataTests(unittest.TestCase):
    def test_parses_scalar_key_value_pairs(self):
        meta = cli.gguf_metadata(_gguf_bytes({"qwen3moe.context_length": 262144, "qwen3moe.block_count": 48}))
        self.assertEqual(262144, meta["qwen3moe.context_length"])
        self.assertEqual(48, meta["qwen3moe.block_count"])

    def test_rejects_a_non_gguf_buffer(self):
        with self.assertRaises(ValueError):
            cli.gguf_metadata(b"not a gguf file")


class ContextEstimateTests(unittest.TestCase):
    def test_kv_cache_scales_with_requested_context(self):
        info = {"weights_bytes": 18 * 1024**3, "max_context": 262144, "kv_bytes_per_token": 98304}
        small = cli.estimate_vram_gb(info, 4096)
        large = cli.estimate_vram_gb(info, 262144)
        self.assertLess(small, large)

    def test_resolve_context_max_falls_back_to_weights_only_when_unknown(self):
        info = {"weights_bytes": 1, "max_context": None, "kv_bytes_per_token": None}
        self.assertIsNone(cli.resolve_context("model", "max", info))

    def test_resolve_context_rejects_a_value_above_the_model_maximum(self):
        info = {"weights_bytes": 1, "max_context": 32768, "kv_bytes_per_token": 1}
        with self.assertRaises(SystemExit):
            cli.resolve_context("model", "65536", info)


class CommandTests(unittest.TestCase):
    @patch("tunnelbox.cli.run_json")
    def test_endpoint_reads_the_pod_ssh_block(self, run_json):
        run_json.return_value = {"ssh": {"ip": "203.0.113.1", "port": 2222}}
        self.assertEqual(("203.0.113.1", 2222), cli.endpoint("pod-id"))
        run_json.assert_called_once_with(["runpodctl", "pod", "get", "pod-id", "--output", "json"])

    def test_generated_pod_name_is_safe_and_unique_per_process(self):
        self.assertRegex(cli.pod_name(), r"^tunnelbox-\d{14}-\d+$")

    @patch("tunnelbox.cli.time.sleep")
    @patch("tunnelbox.cli.subprocess.Popen")
    def test_run_progress_announces_work_without_a_terminal(self, popen, sleep):
        popen.return_value.poll.side_effect = [None, 0]
        popen.return_value.returncode = 0
        stderr = io.StringIO()
        with patch.object(cli.sys, "stderr", stderr):
            result = cli.run_progress(["ollama", "pull", "model"], "Pulling model…")
        self.assertEqual(0, result.returncode)
        self.assertIn("Pulling model…", stderr.getvalue())
        sleep.assert_called_once_with(.1)

    @patch("tunnelbox.cli.model_requirements")
    @patch("tunnelbox.cli.connect")
    @patch("tunnelbox.cli.remote")
    @patch("tunnelbox.cli.run_progress")
    @patch("tunnelbox.cli.ssh")
    @patch("tunnelbox.cli.save_pod")
    @patch("tunnelbox.cli.run_json")
    def test_community_create_uses_only_supported_runpodctl_flags(self, run_json, save_pod, ssh, run_progress, remote, connect, model_requirements):
        model_requirements.return_value = {"weights_bytes": 1, "max_context": None, "kv_bytes_per_token": None}
        run_json.return_value = {"id": "pod-id"}
        ssh.return_value = ["ssh"]
        run_progress.return_value = subprocess.CompletedProcess([], 0)
        remote.return_value = subprocess.CompletedProcess([], 0)
        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / "id_ed25519"
            key.with_suffix(".pub").write_text("ssh-ed25519 public-key")
            args = cli.parser().parse_args(["up", "qwen3-coder:30b", "--gpu", "NVIDIA RTX A5000", "--cloud", "COMMUNITY"])
            with patch.dict(os.environ, {"TUNNELBOX_SSH_KEY": str(key)}):
                cli.cmd_up(args)
        command = run_json.call_args.args[0]
        self.assertNotIn("--public-ip", command)
        self.assertEqual("COMMUNITY", command[command.index("--cloud-type") + 1])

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
