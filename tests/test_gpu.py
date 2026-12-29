"""nvidia-smi の架空の応答で GPU の空き判定を検証する。実機は使わない。"""

import subprocess
import unittest
from unittest.mock import patch

from src.gpu import Busy, idle_gpu

UUID = "GPU-11111111-2222-3333-4444-555555555555"
IDLE = f"2, {UUID}, 0, 0, 32, 8192, Disabled, Disabled\n"


def result(stdout, code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


class IdleGPUTest(unittest.TestCase):
    def setUp(self):
        self.run_smi = self.enterContext(patch("src.gpu.subprocess.run"))

    def test_checks_only_the_requested_device_and_keeps_ids_out_of_the_card(self):
        self.run_smi.side_effect = [result(IDLE), result("gpu_uuid\n")]
        gpu = idle_gpu(2)
        self.assertEqual((gpu.index, gpu.uuid), (2, UUID))
        self.assertEqual(gpu.summary, "GPU 2　使用率 0%　メモリ 32/8192 MiB　計算プロセスなし")
        device, apps = self.run_smi.call_args_list
        self.assertIn("--id=2", device.args[0])
        self.assertIn("--format=csv,noheader,nounits", device.args[0])
        self.assertEqual(apps.args[0], ["nvidia-smi", f"--id={UUID}", "--query-compute-apps=gpu_uuid", "--format=csv"])
        for call in device, apps:
            self.assertEqual(call.kwargs["env"], {"LC_ALL": "C"})
            self.assertGreater(call.kwargs["timeout"], 0)

    def test_non_mig_card_requires_both_fields_to_be_explicitly_unsupported(self):
        self.run_smi.side_effect = [result(IDLE.replace("Disabled", "[N/A]")), result("gpu_uuid\n")]
        self.assertEqual(idle_gpu(2).uuid, UUID)
        for modes in ("Enabled, Disabled", "Disabled, Enabled", "Disabled, [N/A]", "[N/A], Disabled", "?, ?", ","):
            with self.subTest(modes=modes), self.assertRaisesRegex(ValueError, "MIG"):
                self.run_smi.side_effect = [result(IDLE.replace("Disabled, Disabled", modes))]
                idle_gpu(2)

    def test_busy_metrics_identify_the_device_without_exposing_its_id(self):
        for metrics in ("1, 0, 32, 8192", "0, 1, 32, 8192", "0, 0, 33, 8192", "0, 0, 1, 1"):
            with self.subTest(metrics=metrics), self.assertRaises(Busy) as err:
                self.run_smi.side_effect = [result(IDLE.replace("0, 0, 32, 8192", metrics))]
                idle_gpu(2)
            self.assertEqual(err.exception.uuid, UUID)
            self.assertNotIn(UUID, str(err.exception))

    def test_invalid_metrics_do_not_allow_retry(self):
        for metrics in ("0, 0, 0, 0", "0, 0, 3, 1", "0, 0, -1, 8192", "0, 0, 32, [N/A]",
                        "[N/A], 0, 1, 8192", "0, ?, 0, 8192", "0, 0, 0.0, 8192", "101, 0, 0, 8192"):
            with self.subTest(metrics=metrics), self.assertRaises(ValueError) as err:
                self.run_smi.side_effect = [result(IDLE.replace("0, 0, 32, 8192", metrics))]
                idle_gpu(2)
            self.assertNotIsInstance(err.exception, Busy)

    def test_an_idle_sample_does_not_override_a_compute_process(self):
        self.run_smi.side_effect = [result(IDLE), result(f"gpu_uuid\n{UUID}\n")]
        with self.assertRaisesRegex(Busy, "実行中の計算プロセス") as err:
            idle_gpu(2)
        self.assertEqual(err.exception.uuid, UUID)
        self.assertNotIn(UUID, str(err.exception))

    def test_unknown_devices_missing_output_and_warnings_stop_the_check(self):
        for output in ("", IDLE * 2, IDLE.replace("2,", "3,", 1), IDLE.replace(UUID, "GPU-123"),
                       IDLE.replace("GPU-", "MIG-"), IDLE + "extra", "bad row"):
            with self.subTest(output=output), self.assertRaises(ValueError):
                self.run_smi.side_effect = [result(output)]
                idle_gpu(2)
        for output in ("", "pid\n", "gpu_uuid\n[N/A]\n", "gpu_uuid\n\n"):
            with self.subTest(output=output), self.assertRaises(ValueError):
                self.run_smi.side_effect = [result(IDLE), result(output)]
                idle_gpu(2)

    def test_query_errors_never_echo_diagnostics(self):
        for failure in (FileNotFoundError("private"), subprocess.TimeoutExpired("private", 5),
                        UnicodeError("private"), result("private", 1), result(IDLE, stderr="private")):
            for initial in ([], [result(IDLE)]):
                with self.subTest(failure=failure, initial=initial), self.assertRaises(ValueError) as err:
                    self.run_smi.side_effect = [*initial, failure]
                    idle_gpu(2)
                self.assertNotIn("private", str(err.exception))

    def test_invalid_index_never_reaches_nvidia_smi(self):
        for index in (-1, True, 0.0, "1", None, 2**32):
            with self.subTest(index=index), self.assertRaises(ValueError):
                idle_gpu(index)
        self.run_smi.assert_not_called()
