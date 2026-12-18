"""Push local packages to SGW and relay its length-prefixed JSON reports."""

from contextlib import ExitStack
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import socket
import struct
import threading
import time
import uuid

from websockets.exceptions import ConnectionClosed

from .campaign_control import CampaignError, CampaignSocket, CampaignStopped
from .campaign_state import CampaignState, STATE_PATH
from .output_paths import TBM_DIR

try:
    from websocket import WebSocketException
except ImportError:
    SEND_ERRORS = (OSError, ConnectionClosed)
else:
    SEND_ERRORS = (OSError, ConnectionClosed, WebSocketException)

PACKAGES_DIR = TBM_DIR.parent / "Packages"
FILE_NAMES = ("vsp.bin", "dp.bin", "sig.bin")
MAX_JSON_BYTES = 65536
IDLE_SECONDS = 300
JSON_TO_FILE_DELAY_SECONDS = 120
TCP_SEND_BYTES = 256
STAGE_TIMEOUT_SECONDS = 600


def json_frame(message):
    payload = json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if not 0 < len(payload) <= MAX_JSON_BYTES:
        raise ValueError("JSON message exceeds the framing limit")
    return struct.pack("!I", len(payload)) + payload


def send_json(connection, message):
    frame = json_frame(message)
    for offset in range(0, len(frame), TCP_SEND_BYTES):
        connection.sendall(frame[offset:offset + TCP_SEND_BYTES])


def receive_json(connection, stop_event):
    deadline = time.monotonic() + 10
    connection.settimeout(1)

    def read_exact(length):
        data = bytearray()
        while len(data) < length:
            if stop_event.is_set():
                raise OSError("SGW status reception stopped")
            if time.monotonic() >= deadline:
                raise TimeoutError("Incomplete SGW status frame")
            try:
                chunk = connection.recv(length - len(data))
            except socket.timeout:
                continue
            if not chunk:
                raise ValueError("SGW closed an incomplete status frame")
            data.extend(chunk)
        return bytes(data)

    length = struct.unpack("!I", read_exact(4))[0]
    if not 0 < length <= MAX_JSON_BYTES:
        raise ValueError("Invalid SGW JSON length")
    message = json.loads(read_exact(length).decode("utf-8"))
    validate_message(message)
    return message


def validate_status(message):
    if not isinstance(message, dict) or message.get("type") != "campaign_status":
        raise ValueError("Expected campaign_status JSON")
    if message.get("status") not in ("received", "installing", "installed", "failed"):
        raise ValueError("Invalid SGW campaign status")
    if type(message.get("erc")) is not int or not 0 <= message["erc"] <= 0xFFFFFFFF:
        raise ValueError("SGW erc must be an unsigned 32-bit integer")
    if "campaign_id" in message and (
        not isinstance(message["campaign_id"], str) or not message["campaign_id"]
    ):
        raise ValueError("Invalid SGW campaign_id")


def validate_message(message):
    if not isinstance(message, dict):
        raise ValueError("Expected SGW JSON object")
    if message.get("type") == "campaign_status":
        validate_status(message)
    elif message.get("type") in ("file_request", "file_ack"):
        if message.get("file") not in FILE_NAMES:
            raise ValueError("Unknown SGW file")
        if message["type"] == "file_ack" and (
            type(message.get("ok")) is not bool or type(message.get("erc")) is not int
            or not 0 <= message["erc"] <= 0xFFFFFFFF
        ):
            raise ValueError("File ACK requires boolean ok and unsigned 32-bit erc")
    else:
        raise ValueError("Unknown SGW message type")
    for key in ("campaign_id", "attempt_id"):
        if key in message and (not isinstance(message[key], str) or not message[key]):
            raise ValueError(f"Invalid SGW {key}")


@dataclass
class ActivePackage:
    campaign_id: str
    websocket: CampaignSocket
    finished: threading.Event = field(default_factory=threading.Event)
    terminal_received: threading.Event = field(default_factory=threading.Event)
    vin: str = ""
    attempt_id: str = ""
    stage: str = "precheck"
    contacted: bool = False
    json_sent: bool = False
    requested: set = field(default_factory=set)
    verified: set = field(default_factory=set)
    changed: threading.Event = field(default_factory=threading.Event)
    terminal_ok: bool = False

    def snapshot(self, terminal=False, recovery_required=False):
        return {"vin": self.vin, "campaign_id": self.campaign_id, "attempt_id": self.attempt_id,
                "stage": self.stage, "contacted": self.contacted, "terminal": terminal,
                "recovery_required": recovery_required}


class PackageTransfer:
    def __init__(self, report=print, root=PACKAGES_DIR, sgw_ip="192.168.4.112",
                 local_ip="192.168.4.35", port=5001, state_path=STATE_PATH):
        self.report = report
        self.root = Path(root)
        self.sgw_ip = sgw_ip
        self.local_ip = local_ip
        self.port = port
        self.lock = threading.RLock()
        self.active = None
        self.idle_since = None
        self.idle_notified = False
        self.idle_sending = False
        self.state = CampaignState(state_path)
        self.cloud = None
        self.vin = ""
        self.recovered = False
        self.inflight = set()
        self.recovery_notice_logged = False

    def start_idle(self):
        with self.lock:
            if self.active is None:
                self.idle_since = time.monotonic()
                self.idle_notified = False

    def availability(self, available):
        base = f"tcp://{self.sgw_ip}:{self.port}"
        return {
            "type": "campaign_available", "campaignAvailable": available,
            "vspUrl": f"{base}/vsp.bin" if available else "",
            "dpUrl": f"{base}/dp.bin" if available else "",
            "signatureFileName": "sig.bin" if available else ""
        }

    def connect(self):
        return socket.create_connection(
            (self.sgw_ip, self.port), timeout=10, source_address=(self.local_ip, 0)
        )

    def notify_idle(self):
        with self.lock:
            if (self.active is not None or self.idle_since is None or self.idle_notified
                    or self.idle_sending or time.monotonic() - self.idle_since < IDLE_SECONDS):
                return
            if any(entry.get("recovery_required") for entry in self.state.journals()):
                if not self.recovery_notice_logged:
                    self.report("No-campaign notice blocked: SGW reset required")
                    self.recovery_notice_logged = True
                return
            self.idle_sending = True

        def send():
            try:
                with self.lock:
                    if (self.active is not None or self.idle_since is None
                            or time.monotonic() - self.idle_since < IDLE_SECONDS):
                        return
                    with self.connect() as connection:
                        send_json(connection, self.availability(False))
                    self.idle_notified = True
                    self.report("SGW notified: no campaign available after five idle minutes")
            except OSError as error:
                self.report(f"ERROR sending no-campaign notice to SGW: {error}")
            finally:
                with self.lock:
                    self.idle_sending = False

        threading.Thread(target=send, name="sgw-idle-notice", daemon=True).start()

    def run(self, websocket, campaign, vin, simulate=False):
        self.start_idle()
        active = ActivePackage(campaign["campaign_id"], websocket, vin=vin,
                               attempt_id=campaign.get("attempt_id") or str(uuid.uuid4()))
        self.reconnect(websocket.websocket, vin)
        with self.lock:
            if self.active is not None:
                raise CampaignError("VEHICLE_BUSY", "Another SGW package is active", True)
            self.active = active
            self.idle_since = None
            self.idle_notified = False
        try:
            if any(entry.get("recovery_required") for entry in self.state.journals()):
                raise CampaignError("SGW_RECOVERY_REQUIRED", "Confirm SGW reset before starting another transfer")
            websocket.check_active()
            with ExitStack() as stack:
                sources = self.precheck(campaign.get("package_name"), stack)
                self.journal(active)
                self.emit(active, "campaign_ack", package_name=campaign["package_name"])
                if simulate:
                    self.stage(active, "waiting_install")
                    self.report("Simulation: no transfer; installation cannot be confirmed without file verification")
                else:
                    self.stage(active, "connecting_sgw")
                    connection = None
                    for attempt in range(3):
                        websocket.check_active()
                        try:
                            connection = self.connect()
                            break
                        except OSError as error:
                            if attempt == 2:
                                raise CampaignError("SGW_UNREACHABLE", str(error)[:200], True) from error
                            self.report(f"SGW unavailable; retry {attempt + 1}/2")
                            if websocket.stop_event.wait(2 ** (attempt + 1)):
                                websocket.check_active()
                    with connection:
                        active.contacted = True
                        self.stage(active, "sending_json")
                        with self.lock:
                            send_json(connection, self.availability(True))
                            active.json_sent = True
                    ready_at = time.monotonic() + JSON_TO_FILE_DELAY_SECONDS
                    for index, (name, source, digest, size) in enumerate(sources):
                        if active.terminal_received.is_set():
                            break
                        self.stage(active, f"waiting_{name}_request")
                        self.wait(active, lambda: name in active.requested and
                                  (index > 0 or time.monotonic() >= ready_at), "SGW_REQUEST_TIMEOUT")
                        if active.terminal_received.is_set():
                            break
                        self.stage(active, f"sending_{name}", total_bytes=size)
                        sent, last_progress = 0, time.monotonic()
                        checksum = hashlib.sha256()
                        deadline = time.monotonic() + STAGE_TIMEOUT_SECONDS
                        with self.connect() as connection:
                            while True:
                                websocket.check_active()
                                if active.terminal_received.is_set():
                                    break
                                if time.monotonic() >= deadline:
                                    raise CampaignError("FILE_TRANSFER_TIMEOUT", f"Timed out sending {name}")
                                chunk = source.read(TCP_SEND_BYTES)
                                if not chunk:
                                    break
                                connection.sendall(chunk)
                                checksum.update(chunk)
                                sent += len(chunk)
                                if time.monotonic() - last_progress >= 15:
                                    self.emit(active, "campaign_stage", stage=active.stage,
                                              bytes_sent=sent, total_bytes=size)
                                    last_progress = time.monotonic()
                            if active.terminal_received.is_set():
                                break
                            if sent != size or checksum.hexdigest() != digest:
                                raise CampaignError("PACKAGE_FILE_CHANGED", f"{name} changed during transfer")
                            self.stage(active, f"waiting_{name}_ack", bytes_sent=sent, total_bytes=size)
                        self.wait(active, lambda: name in active.verified, "SGW_FILE_ACK_TIMEOUT")
                    if not active.terminal_received.is_set():
                        self.stage(active, "waiting_install")
                self.wait(active, active.terminal_received.is_set, "SGW_STATUS_TIMEOUT")
        except CampaignStopped:
            self.fail(active, "CAMPAIGN_CANCELLED", "Campaign stopped", False)
            raise
        except CampaignError as error:
            self.fail(active, error.code, str(error), error.retryable and not active.contacted)
        except OSError as error:
            self.fail(active, "FILE_TRANSFER_FAILED" if active.contacted else "PACKAGE_READ_FAILED",
                      str(error)[:200], False)
        finally:
            if active.contacted and not active.terminal_ok:
                self.journal(active, terminal=True, recovery_required=True)
            with self.lock:
                if self.active is active:
                    self.active = None
                    self.idle_since = time.monotonic()
                    self.idle_notified = False

    def precheck(self, package_name, stack):
        if (not isinstance(package_name, str) or not package_name
                or "/" in package_name or "\\" in package_name or package_name in (".", "..")):
            raise CampaignError("PACKAGE_PATH_INVALID", "Package must be a single folder name")
        root = self.root.resolve()
        directory = (root / package_name).resolve()
        if directory.parent != root:
            raise CampaignError("PACKAGE_PATH_INVALID", "Package is outside Packages")
        if not directory.is_dir():
            raise CampaignError("PACKAGE_NOT_FOUND", f"Package {package_name} is not available on TBM")
        sources = []
        for name in FILE_NAMES:
            path = directory / name
            if path.resolve().parent != directory:
                raise CampaignError("PACKAGE_PATH_INVALID", f"Invalid package file {name}")
            if not path.is_file():
                raise CampaignError("PACKAGE_FILE_MISSING", f"Missing or nonregular {name}")
            try:
                source = stack.enter_context(path.open("rb"))
            except FileNotFoundError as error:
                raise CampaignError("PACKAGE_FILE_MISSING", f"Missing {name}") from error
            except OSError as error:
                raise CampaignError("PACKAGE_READ_FAILED", f"Cannot read {name}: {error}") from error
            checksum, size = hashlib.sha256(), 0
            for chunk in iter(lambda: source.read(65536), b""):
                checksum.update(chunk)
                size += len(chunk)
            if not size:
                raise CampaignError("PACKAGE_FILE_EMPTY", f"Empty {name}")
            source.seek(0)
            sources.append((name, source, checksum.hexdigest(), size))
        return sources

    def wait(self, active, condition, code):
        deadline = time.monotonic() + STAGE_TIMEOUT_SECONDS
        while not condition():
            active.websocket.check_active()
            if active.terminal_received.is_set():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CampaignError(code, f"SGW timeout: {active.stage}")
            active.changed.wait(min(remaining, 0.2))
            active.changed.clear()

    def journal(self, active, terminal=False, recovery_required=False):
        self.state.save(active.snapshot(terminal, recovery_required))

    def stage(self, active, stage, **details):
        with self.lock:
            active.stage = stage
            self.journal(active)
            self.report(f"Campaign {active.campaign_id}: {stage}")
            self.emit(active, "campaign_stage", stage=stage, **details)

    def fail(self, active, code, reason, retryable):
        with self.lock:
            if active.terminal_received.is_set():
                return
            active.terminal_received.set()
            active.changed.set()
            recovery_required = active.contacted or code == "SGW_RECOVERY_REQUIRED"
            self.report(f"Campaign {active.campaign_id}: {code} - {reason[:200]}")
            self.emit(active, "campaign_failed", error_code=code, reason=reason[:300],
                      stage=active.stage, retryable=retryable, recovery_required=recovery_required,
                      journal=None if code == "SGW_RECOVERY_REQUIRED" else active.snapshot(True, recovery_required))

    def handle_status(self, message):
        validate_message(message)
        with self.lock:
            active = self.active
            if active is None:
                raise ValueError("SGW status has no active campaign")
            for key in ("campaign_id", "attempt_id"):
                if key in message and message[key] != getattr(active, key):
                    raise ValueError(f"SGW {key} mismatch")
            if active.websocket.stop_event.is_set() or active.terminal_received.is_set():
                raise ValueError(f"SGW report is for stopped/finished campaign {active.campaign_id}")
            kind = message["type"]
            if kind in ("file_request", "file_ack"):
                name = message["file"]
                if not active.json_sent:
                    raise ValueError("File message arrived before campaign JSON")
                if name in active.verified or (kind == "file_request" and name in active.requested):
                    self.report(f"Ignored duplicate SGW {kind}: {name}")
                    return
                expected = FILE_NAMES[len(active.verified)]
                if name != expected:
                    raise ValueError(f"Expected {expected}, received {name}")
                if kind == "file_request":
                    active.requested.add(name)
                else:
                    if not message["ok"] or message["erc"] != 0:
                        self.emit(active, "sgw_file", report=message)
                        self.fail(active, f"SGW_ERC_{message['erc']}" if message["erc"] else "SGW_FILE_REJECTED",
                                  f"SGW rejected {name}", False)
                        return
                    if active.stage != f"waiting_{name}_ack":
                        raise ValueError(f"Unexpected verification ACK for {name}")
                    active.verified.add(name)
                self.emit(active, "sgw_file", report=message)
                self.report(f"SGW {kind}: {name}")
            else:
                if (message["status"] == "installed" and message["erc"] == 0
                        and len(active.verified) != len(FILE_NAMES)):
                    raise ValueError("Installation reported before file verification completed")
                terminal = message["status"] in ("installed", "failed") or message["erc"] != 0
                terminal_ok = message["status"] == "installed" and message["erc"] == 0
                self.emit(active, "sgw_status", report=message, retryable=False,
                          recovery_required=terminal and not terminal_ok,
                          journal=active.snapshot(True, not terminal_ok) if terminal else None)
                if terminal:
                    active.terminal_ok = terminal_ok
                    active.terminal_received.set()
                    active.finished.set()
                self.report(f"SGW {message['status']}; ERC={message['erc']}")
            active.changed.set()

    def emit(self, active, message_type, journal=None, **fields):
        with self.lock:
            self.state.enqueue(active.vin, {"type": message_type, "campaign_id": active.campaign_id,
                                          "attempt_id": active.attempt_id, **fields}, journal=journal)
            self.flush_reports()

    def flush_reports(self, replay=False):
        with self.lock:
            if self.cloud is None or not self.vin:
                return
            if replay:
                self.inflight.clear()
            for message in self.state.pending(self.vin):
                if message["message_id"] in self.inflight:
                    continue
                try:
                    self.cloud.send(json.dumps(message))
                    self.inflight.add(message["message_id"])
                except SEND_ERRORS as error:
                    self.report(f"Cloud unavailable; report saved: {str(error)[:120]}")
                    return

    def reconnect(self, websocket, vin=None):
        with self.lock:
            self.cloud = websocket
            self.vin = vin or self.vin
            self.inflight.clear()
            if not self.recovered:
                for entry in self.state.journals():
                    if not entry.get("terminal"):
                        self.state.enqueue(entry["vin"], {
                            "type": "campaign_failed", "campaign_id": entry["campaign_id"],
                            "attempt_id": entry["attempt_id"], "stage": entry["stage"],
                            "error_code": "CAMPAIGN_INTERRUPTED", "reason": "TBM restarted during campaign",
                            "retryable": not entry["contacted"], "recovery_required": entry["contacted"]
                        }, journal={**entry, "terminal": True, "recovery_required": entry["contacted"]})
                self.recovered = True
            if self.active is not None and not self.active.websocket.stop_event.is_set():
                self.active.websocket.websocket = websocket
            self.flush_reports()

    def acknowledge(self, message_id):
        if not isinstance(message_id, str) or not message_id:
            raise ValueError("Invalid server report acknowledgement")
        with self.lock:
            self.state.acknowledge(self.vin, message_id)
            self.inflight.discard(message_id)

    def confirm_reset(self):
        with self.lock:
            if self.active is not None:
                raise CampaignError("VEHICLE_BUSY", "Cannot clear recovery while a campaign is active")
            self.state.confirm_reset()
            self.recovery_notice_logged = False
            self.report("Operator confirmed SGW reset; recovery lock cleared")
