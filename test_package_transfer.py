"""Request/verification-gated SGW transfer and durable recovery checks."""

import json
from pathlib import Path
import socket
import struct
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from tbm import package_transfer as protocol, sgw_responder
from tbm.campaign_control import CampaignSocket, CampaignStopped


class PackageTransferTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.directory = self.root / "SGW_Package"
        self.directory.mkdir()
        for index, name in enumerate(protocol.FILE_NAMES):
            (self.directory / name).write_bytes(bytes([index + 1]) * (70000 + index))
        self.state_path = self.root / "state.sqlite3"
        self.flow = protocol.PackageTransfer(Mock(), self.root, state_path=self.state_path)
        self.raw = Mock()
        self.ws = CampaignSocket(self.raw, threading.Event())
        self.campaign = {"campaign_id": "campaign-1", "package_name": "SGW_Package", "attempt_id": "attempt-1"}

    def messages(self):
        return [json.loads(call.args[0]) for call in self.raw.send.call_args_list]

    def request(self, name):
        self.flow.handle_status({"type": "file_request", "file": name})

    def ack(self, name, ok=True, erc=0):
        self.flow.handle_status({"type": "file_ack", "file": name, "ok": ok, "erc": erc})

    def test_exact_delay_and_each_verification_gate_with_256_byte_sends(self):
        now = 100.0
        connections = []
        closed = []

        def wait(seconds):
            nonlocal now
            self.assertEqual(len(connections), 1)
            self.assertEqual(closed, [0])
            self.assertNotIn("dp.bin", self.flow.active.requested)
            now = min(220, now + seconds)

        def connect():
            index = len(connections)
            if index:
                self.assertGreaterEqual(now, 220)
                self.assertEqual(closed, list(range(index)))
                self.assertEqual(self.flow.active.verified, set(protocol.FILE_NAMES[:index - 1]))
            connection = MagicMock()
            connection.__enter__.return_value = connection

            def close(*args):
                closed.append(index)
                if index == 0:
                    self.request("vsp.bin")
                    with self.assertRaises(ValueError):
                        self.request("dp.bin")
                else:
                    name = protocol.FILE_NAMES[index - 1]
                    self.assertEqual(self.flow.active.stage, f"waiting_{name}_ack")
                    with self.assertRaises(ValueError):
                        self.flow.handle_status({"type": "campaign_status", "status": "installed", "erc": 0})
                    self.ack(name)
                    self.ack(name)
                    if index < 3:
                        self.request(protocol.FILE_NAMES[index])
                    else:
                        self.flow.handle_status({"type": "campaign_status", "status": "installed", "erc": 0})
            connection.__exit__.side_effect = close
            connections.append(connection)
            return connection

        with patch.object(protocol.time, "monotonic", side_effect=lambda: now), \
                patch.object(threading.Event, "wait", side_effect=wait), \
                patch.object(self.flow, "connect", side_effect=connect):
            self.flow.run(self.ws, self.campaign, "VIN1")
        self.assertEqual(now, 220)
        self.assertEqual(len(connections), 4)
        for index, connection in enumerate(connections):
            chunks = [call.args[0] for call in connection.__enter__.return_value.sendall.call_args_list]
            self.assertTrue(all(0 < len(chunk) <= 256 for chunk in chunks))
            expected = (protocol.json_frame(self.flow.availability(True)) if not index else
                        (self.directory / protocol.FILE_NAMES[index - 1]).read_bytes())
            self.assertEqual(b"".join(chunks), expected)
        self.assertFalse(self.flow.state.journals()[0]["recovery_required"])
        self.assertEqual(self.messages()[-1]["report"]["status"], "installed")

    def test_loopback_raw_files_and_callback_frames(self):
        errors, received = [], []
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(4)
            listener.settimeout(3)
            self.flow.sgw_ip = self.flow.local_ip = "127.0.0.1"
            self.flow.port = listener.getsockname()[1]
            receiver = sgw_responder.SgwResponder(
                Mock(), local_ip="127.0.0.1", sgw_ip="127.0.0.1", tcp_port=0,
                receive_dir=self.root, on_file_received=Mock(), on_status_received=self.flow.handle_status
            )
            receiver.files_received = 2
            receiver.start()
            self.addCleanup(receiver.stop)

            def callback(message):
                with socket.create_connection(receiver.listener.getsockname(), timeout=3) as connection:
                    for byte in protocol.json_frame(message):
                        connection.sendall(bytes([byte]))
                    connection.shutdown(socket.SHUT_WR)
                    self.assertEqual(connection.recv(1), b"")

            def sgw():
                try:
                    for index in range(4):
                        connection, _ = listener.accept()
                        with connection:
                            connection.settimeout(3)
                            data = bytearray()
                            while True:
                                chunk = connection.recv(4096)
                                if not chunk:
                                    break
                                data.extend(chunk)
                            received.append(bytes(data))
                        if index:
                            callback({"type": "file_ack", "file": protocol.FILE_NAMES[index - 1],
                                      "ok": True, "erc": 0})
                        if index < 3:
                            callback({"type": "file_request", "file": protocol.FILE_NAMES[index]})
                    callback({"type": "campaign_status", "status": "installed", "erc": 0})
                except (AssertionError, OSError, ValueError) as error:
                    errors.append(error)
                    self.ws.stop_event.set()

            worker = threading.Thread(target=sgw)
            worker.start()
            try:
                with patch.object(protocol, "JSON_TO_FILE_DELAY_SECONDS", 0), \
                        patch.object(protocol, "STAGE_TIMEOUT_SECONDS", 3):
                    self.flow.run(self.ws, self.campaign, "VIN1")
            finally:
                self.ws.stop_event.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(received[0], protocol.json_frame(self.flow.availability(True)))
        self.assertEqual(received[1:], [(self.directory / name).read_bytes() for name in protocol.FILE_NAMES])

    def test_missing_package_missing_empty_and_invalid_paths_never_contact_sgw(self):
        for name, code in (("absent", "PACKAGE_NOT_FOUND"), ("../outside", "PACKAGE_PATH_INVALID")):
            with patch.object(self.flow, "connect") as connect:
                self.flow.run(self.ws, {**self.campaign, "package_name": name}, "VIN1")
                connect.assert_not_called()
                self.assertEqual(self.messages()[-1]["error_code"], code)
        for contents, code in ((None, "PACKAGE_FILE_MISSING"), (b"", "PACKAGE_FILE_EMPTY")):
            path = self.directory / "sig.bin"
            if contents is None:
                path.unlink()
            else:
                path.write_bytes(contents)
            with patch.object(self.flow, "connect") as connect:
                self.flow.run(self.ws, self.campaign, "VIN1")
                connect.assert_not_called()
                self.assertEqual(self.messages()[-1]["error_code"], code)
                self.assertFalse(self.messages()[-1]["retryable"])
                self.assertFalse(self.messages()[-1]["recovery_required"])

    def test_timeout_cancel_negative_ack_and_partial_send_require_recovery(self):
        for outcome in ("timeout", "cancel", "negative", "partial"):
            with self.subTest(outcome=outcome):
                self.flow.confirm_reset()
                calls = []

                def connect():
                    connection = MagicMock()
                    if not calls and outcome != "timeout":
                        connection.__exit__.side_effect = lambda *args: self.request("vsp.bin")
                    elif outcome == "negative":
                        connection.__exit__.side_effect = lambda *args: self.ack("vsp.bin", False, 8)
                    elif outcome == "partial":
                        connection.__enter__.return_value.sendall.side_effect = OSError("broken pipe")
                    calls.append(connection)
                    return connection

                def interrupt(seconds):
                    if outcome == "cancel":
                        self.ws.stop_event.set()

                self.ws.stop_event.clear()
                with patch.object(self.flow, "connect", side_effect=connect), \
                        patch.object(protocol, "JSON_TO_FILE_DELAY_SECONDS", 0), \
                        patch.object(protocol, "STAGE_TIMEOUT_SECONDS", 0 if outcome == "timeout" else 600), \
                        patch.object(threading.Event, "wait", side_effect=interrupt):
                    if outcome == "cancel":
                        with self.assertRaises(CampaignStopped):
                            self.flow.run(self.ws, self.campaign, "VIN1")
                    else:
                        self.flow.run(self.ws, self.campaign, "VIN1")
                self.assertTrue(self.flow.state.journals()[0]["recovery_required"])
                self.assertFalse(self.messages()[-1].get("retryable", True))
                self.ws.stop_event.clear()
                with patch.object(self.flow, "connect") as connect_again:
                    self.flow.run(self.ws, self.campaign, "VIN1")
                    connect_again.assert_not_called()
                self.assertTrue(self.flow.state.journals()[0]["recovery_required"])

    def test_restart_replays_reports_until_server_ack_and_rejects_stale_frames(self):
        entry = {"vin": "VIN1", "campaign_id": "campaign-1", "attempt_id": "attempt-1",
                 "stage": "sending_vsp.bin", "contacted": True, "terminal": False}
        self.flow.state.save(entry)
        replacement = protocol.PackageTransfer(Mock(), self.root, state_path=self.state_path)
        replacement.reconnect(self.raw, "VIN1")
        report = self.messages()[-1]
        self.assertEqual(report["error_code"], "CAMPAIGN_INTERRUPTED")
        self.assertTrue(report["recovery_required"])
        self.assertEqual(len(replacement.state.pending("VIN1")), 1)
        replacement.reconnect(self.raw, "VIN1")
        self.assertEqual(self.messages()[-1]["message_id"], report["message_id"])
        replacement.acknowledge(report["message_id"])
        self.assertEqual(replacement.state.pending("VIN1"), [])
        replacement.active = protocol.ActivePackage("campaign-1", self.ws, attempt_id="attempt-1", json_sent=True)
        with self.assertRaises(ValueError):
            replacement.handle_status({"type": "file_request", "file": "vsp.bin", "attempt_id": "old"})

    def test_precontact_connection_retries_are_bounded_and_retryable(self):
        with patch.object(self.flow, "connect", side_effect=OSError("unreachable")) as connect, \
                patch.object(self.ws.stop_event, "wait", return_value=False) as wait:
            self.flow.run(self.ws, self.campaign, "VIN1")
        self.assertEqual(connect.call_count, 3)
        self.assertEqual([call.args[0] for call in wait.call_args_list], [2, 4])
        self.assertEqual(self.messages()[-1]["error_code"], "SGW_UNREACHABLE")
        self.assertTrue(self.messages()[-1]["retryable"])
        self.assertFalse(self.messages()[-1]["recovery_required"])

    def test_request_and_verification_ack_timeouts_never_send_next_file(self):
        for requested, code in ((False, "SGW_REQUEST_TIMEOUT"), (True, "SGW_FILE_ACK_TIMEOUT")):
            with self.subTest(requested=requested):
                self.flow.confirm_reset()
                now = 0
                connections = []

                def connect():
                    connection = MagicMock()
                    if not connections and requested:
                        connection.__exit__.side_effect = lambda *args: self.request("vsp.bin")
                    connections.append(connection)
                    return connection

                def elapsed(seconds):
                    nonlocal now
                    now += 600

                with patch.object(self.flow, "connect", side_effect=connect), \
                        patch.object(protocol.time, "monotonic", side_effect=lambda: now), \
                        patch.object(threading.Event, "wait", side_effect=elapsed), \
                        patch.object(protocol, "JSON_TO_FILE_DELAY_SECONDS", 0 if requested else 120):
                    self.flow.run(self.ws, self.campaign, "VIN1")
                self.assertEqual(self.messages()[-1]["error_code"], code)
                self.assertEqual(len(connections), 2 if requested else 1)

    def test_terminal_report_survives_cloud_disconnect_and_new_manager(self):
        self.flow.reconnect(self.raw, "VIN1")
        self.flow.active = protocol.ActivePackage("campaign-1", self.ws, vin="VIN1",
                                                  attempt_id="attempt-1", contacted=True)
        self.flow.active.verified.update(protocol.FILE_NAMES)
        self.raw.send.side_effect = OSError("cloud unavailable")
        self.flow.handle_status({"type": "campaign_status", "status": "installed", "erc": 0})
        self.flow.fail(self.flow.active, "SGW_STATUS_TIMEOUT", "Concurrent timeout", False)
        self.assertTrue(self.flow.state.journals()[0]["terminal"])
        self.assertFalse(self.flow.state.journals()[0]["recovery_required"])
        replacement = protocol.PackageTransfer(Mock(), self.root, state_path=self.state_path)
        cloud = Mock()
        replacement.reconnect(cloud, "VIN1")
        report = json.loads(cloud.send.call_args.args[0])
        self.assertEqual(report["report"]["status"], "installed")
        replacement.acknowledge(report["message_id"])
        self.assertEqual(replacement.state.pending("VIN1"), [])

    def test_idle_notice_waits_five_minutes_and_never_bypasses_recovery_lock(self):
        with patch.object(protocol.time, "monotonic", return_value=0) as clock, \
                patch.object(protocol.threading, "Thread",
                             side_effect=lambda target, **kwargs: SimpleNamespace(start=target)), \
                patch.object(self.flow, "connect", return_value=MagicMock()) as connect:
            self.flow.start_idle()
            clock.return_value = 299
            self.flow.notify_idle()
            connect.assert_not_called()
            clock.return_value = 300
            self.flow.notify_idle()
            clock.return_value = 600
            self.flow.notify_idle()
            self.assertEqual(connect.call_count, 1)
            self.flow.state.save({"vin": "VIN1", "recovery_required": True, "terminal": True})
            self.flow.start_idle()
            clock.return_value = 900
            self.flow.notify_idle()
            self.assertEqual(connect.call_count, 1)
            self.flow.confirm_reset()
            self.flow.notify_idle()
            self.assertEqual(connect.call_count, 2)

    def test_package_simulation_never_bypasses_verification_or_fakes_installation(self):
        def report(text):
            if text.startswith("Simulation:"):
                with self.assertRaises(ValueError):
                    self.flow.handle_status({"type": "campaign_status", "status": "installed", "erc": 0})
                self.flow.handle_status({"type": "campaign_status", "status": "failed", "erc": 5})

        self.flow.report.side_effect = report
        with patch.object(self.flow, "connect") as connect:
            self.flow.run(self.ws, self.campaign, "VIN1", simulate=True)
            connect.assert_not_called()
        forwarded = [message["report"] for message in self.messages() if message["type"] == "sgw_status"]
        self.assertEqual(forwarded, [{"type": "campaign_status", "status": "failed", "erc": 5}])

    def test_framing_rejects_invalid_and_incomplete_messages(self):
        for chunks in ([b""], [struct.pack("!I", 65537)], [struct.pack("!I", 4), b"null"],
                       [struct.pack("!I", 2), b"{", b""]):
            connection = Mock()
            connection.recv.side_effect = chunks
            with self.assertRaises(ValueError):
                protocol.receive_json(connection, threading.Event())
        for message in ({"type": "file_request", "file": "other.bin"},
                        {"type": "file_ack", "file": "vsp.bin", "ok": True, "erc": True}):
            with self.assertRaises(ValueError):
                protocol.validate_message(message)
        connection = Mock()
        message = {"text": "\u00e9" * 400}
        protocol.send_json(connection, message)
        chunks = [call.args[0] for call in connection.sendall.call_args_list]
        self.assertTrue(all(len(chunk) <= 256 for chunk in chunks))
        self.assertEqual(b"".join(chunks), protocol.json_frame(message))


if __name__ == "__main__":
    unittest.main()
