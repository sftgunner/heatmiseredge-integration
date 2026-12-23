"""Tests for the passive monitor's RTU stream and transaction handling."""

import datetime
import importlib.util
from pathlib import Path
import queue
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "rs485_monitor", Path(__file__).resolve().parents[1] / "tools" / "rs485_monitor.py"
)
monitor = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = monitor
spec.loader.exec_module(monitor)

READ = bytes.fromhex("03 03 00 00 00 0a c4 2f")
READ_REPLY = bytes.fromhex(
    "03 03 14 00 27 00 00 00 c6 ff fe 00 00 00 00 00 a0 00 01 00 01 00 02 a6 b4"
)
WRITE = bytes.fromhex("02 06 00 2f 0c 17 fd 3e")
EXCEPTION = bytes.fromhex("03 83 02 61 31")
MULTI_WRITE = bytes.fromhex("03 10 00 1e 00 02 04 00 01 00 02 a8 96")
MULTI_REPLY = bytes.fromhex("03 10 00 1e 00 02 20 2c")
BROADCAST = bytes.fromhex("00 06 00 2f 0c 17 fc dc")
NOW = datetime.datetime(2026, 12, 23, tzinfo=datetime.timezone.utc)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.warnings = []
        self.decoder = monitor.RtuDecoder(self.events.append, self.warnings.append)

    def feed(self, frame, now=0):
        for byte in frame:
            self.decoder.feed(byte, NOW, now)

    def test_reads_and_write_echoes_are_matched(self):
        self.feed(READ)
        self.feed(READ_REPLY, 0.1)
        self.assertEqual(self.events[-1].status, "RESPONSE SEEN")
        self.assertIn("39, 0, 198, 65534", self.events[-1].response_details)
        self.feed(WRITE, 0.2)
        self.feed(WRITE, 0.3)
        self.assertEqual(self.events[-1].status, "RESPONSE SEEN")
        self.assertIn("direction cannot be verified", self.events[-1].response_details)
        self.feed(MULTI_WRITE, 0.4)
        self.feed(MULTI_REPLY, 0.5)
        self.assertEqual(self.events[-1].status, "RESPONSE SEEN")
        self.assertEqual(self.events[-1].request, MULTI_WRITE)

    def test_response_time_uses_first_captured_bytes(self):
        for index, byte in enumerate(READ):
            self.decoder.feed(byte, NOW, 5 + index * 0.01)
        self.assertIsNone(self.events[-1].response_ms)
        for index, byte in enumerate(READ_REPLY):
            self.decoder.feed(byte, NOW, 6 + index * 0.02)
        self.assertAlmostEqual(self.events[-1].response_ms, 1000)

    def test_response_time_for_late_and_exception_responses(self):
        self.feed(WRITE, 1)
        self.decoder.tick(1.11)
        self.assertIsNone(self.events[-1].response_ms)
        self.feed(WRITE, 1.25)
        self.assertEqual(self.events[-1].status, "LATE RESPONSE")
        self.assertAlmostEqual(self.events[-1].response_ms, 250)
        self.feed(READ, 2)
        self.feed(EXCEPTION, 2.25)
        self.assertEqual(self.events[-1].status, "EXCEPTION")
        self.assertAlmostEqual(self.events[-1].response_ms, 250)
        self.feed(EXCEPTION, 3)
        self.assertEqual(self.events[-1].status, "UNMATCHED FRAME")
        self.assertIsNone(self.events[-1].response_ms)

    def test_missing_late_exception_and_stopped_requests(self):
        self.feed(WRITE)
        self.decoder.tick(0.099)
        self.assertEqual(self.events[-1].status, "PENDING")
        self.decoder.tick(0.1)
        self.assertEqual(self.events[-1].status, "NO RESPONSE SEEN")
        self.feed(WRITE, 0.2)
        self.assertEqual(self.events[-1].status, "LATE RESPONSE")
        self.feed(READ, 1)
        self.feed(EXCEPTION, 1.05)
        self.assertEqual(self.events[-1].status, "EXCEPTION")
        self.assertIn("code 2", self.events[-1].response_details)
        self.feed(READ, 2)
        self.decoder.finish(2.05)
        self.assertEqual(self.events[-1].status, "CAPTURE ENDED")

    def test_next_request_flags_missing_but_broadcast_does_not_wait(self):
        self.feed(READ)
        self.feed(BROADCAST, 1)
        self.assertEqual(self.events[-2].status, "NO RESPONSE SEEN")
        self.assertEqual(self.events[-1].status, "BROADCAST")
        self.decoder.tick(20)
        self.assertEqual(self.events[-1].status, "BROADCAST")

    def test_crc_corruption_is_reported_and_next_frame_recovers(self):
        self.feed(b"\xff" + READ[:-1] + b"\x00", 0)
        self.decoder.tick(1)
        self.assertTrue(self.warnings)
        self.feed(WRITE, 2)
        self.assertEqual(self.events[-1].request, WRITE)
        self.assertEqual(self.events[-1].status, "PENDING")

    def test_capture_is_read_only_and_creates_unique_byte_logs(self):
        serial_module = types.ModuleType("serial")
        serial_module.SerialException = type("SerialException", (OSError,), {})
        data = READ + READ_REPLY
        stops = []

        class FakeSerial:
            def __init__(self, port, baudrate, **kwargs):
                self.remaining = bytearray(data)
                self.stop = stops[-1]
                self.settings = (port, baudrate, kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size):
                self.assert_read_size(size)
                byte = bytes(self.remaining[:1])
                del self.remaining[:1]
                if not self.remaining:
                    self.stop.set()
                return byte

            @staticmethod
            def assert_read_size(size):
                if size != 1:
                    raise AssertionError("Expected one-byte reads")

        serial_module.Serial = FakeSerial
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(sys.modules, {"serial": serial_module}), \
                    patch.object(monitor.Path, "cwd", return_value=Path(directory)):
                for _ in range(2):
                    events = queue.Queue()
                    stops.append(threading.Event())
                    monitor.capture("test-port", events, stops[-1])
                    messages = []
                    while not events.empty():
                        messages.append(events.get_nowait())
                    self.assertFalse(any(kind == "error" for kind, _ in messages))
                    self.assertTrue(any(kind == "transaction" and item.status == "RESPONSE SEEN"
                                        for kind, item in messages))
            logs = list(Path(directory).glob("rs485-capture-*.log"))
            self.assertEqual(len(logs), 2)
            for log in logs:
                self.assertEqual(bytes.fromhex("".join(line.split()[1] for line in log.read_text().splitlines())), data)


if __name__ == "__main__":
    unittest.main()
