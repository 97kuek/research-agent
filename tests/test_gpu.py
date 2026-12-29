"""nvidia-smi の架空の応答で GPU の空き判定を検証する。実機は使わない。"""

import subprocess
import unittest
from unittest.mock import patch

from src.gpu import Busy, idle_gpu

UUID = "GPU-11111111-2222-3333-4444-555555555555"
IDLE = f"2, {UUID}, 0, 0, 32, 8192, Disabled, Disabled\n"


def result(stdout, stderr=""):
    return subprocess.CompletedProcess([], 0, stdout, stderr)


class IdleGPUTest(unittest.TestCase):
    def setUp(self):
        self.run_smi = self.enterContext(patch("src.gpu.subprocess.run"))

    def test_checks_only_the_requested_device_and_keeps_ids_out_of_the_card(self):
        self.run_smi.side_effect = [result(IDLE), result("gpu_uuid\n")]
        gpu = idle_gpu(2)
        self.assertEqual((gpu.index, gpu.uuid), (2, UUID))
        self.assertNotIn(UUID, gpu.summary)
        device, apps = self.run_smi.call_args_list
        self.assertIn("--id=2", device.args[0])
        self.assertIn(f"--id={UUID}", apps.args[0])

    def test_busy_metrics_identify_the_device_without_exposing_its_id(self):
        for metrics in ("1, 0, 32, 8192", "0, 1, 32, 8192", "0, 0, 33, 8192"):
            with self.subTest(metrics=metrics), self.assertRaises(Busy) as err:
                self.run_smi.side_effect = [result(IDLE.replace("0, 0, 32, 8192", metrics))]
                idle_gpu(2)
            self.assertEqual(err.exception.uuid, UUID)
            self.assertNotIn(UUID, str(err.exception))

    def test_an_idle_sample_does_not_override_a_compute_process(self):
        self.run_smi.side_effect = [result(IDLE), result(f"gpu_uuid\n{UUID}\n")]
        with self.assertRaises(Busy) as err:
            idle_gpu(2)
        self.assertEqual(err.exception.uuid, UUID)
        self.assertNotIn(UUID, str(err.exception))

    def test_unknown_devices_missing_output_and_warnings_stop_the_check(self):
        for responses in ([result(IDLE.replace("2,", "3,", 1))], [result(IDLE.replace("Disabled", "Enabled"))],
                          [result(IDLE.replace("32", "[N/A]"))], [result(IDLE, stderr="warning")],
                          [result(IDLE), result("")]):
            with self.subTest(responses=responses), self.assertRaises(ValueError) as err:
                self.run_smi.side_effect = responses
                idle_gpu(2)
            self.assertNotIsInstance(err.exception, Busy)
