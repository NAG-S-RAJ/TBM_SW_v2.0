"""TBM-owned SGW TCP/TLS receiver for an isolated lab."""

import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .output_paths import MANIFEST_DIR, ensure_output_dir, set_file_owner
from .package_transfer import receive_json


LOCAL_IP = "192.168.4.35"
SGW_IP = "192.168.4.112"
TCP_PORT = 5000
MANIFEST_TIMEOUT_SECONDS = 60
MAX_MANIFEST_BYTES = 16 * 1024 * 1024


class SgwResponder:
    """Own the TBM TCP/TLS and optional ECU-mapping listeners."""

    def __init__(self, report, local_ip=LOCAL_IP, endpoint_ip=None,
                 sgw_ip=SGW_IP, tcp_port=TCP_PORT, cert=None, key=None, client_ca=None,
                 listen_mapping=False, mapping_port=2100, interface="eth0", capture=None, probe=False,
                 receive_dir=None, on_file_received=None, on_status_received=None):
        self.report = report
        self.local_ip = local_ip
        self.endpoint_ip = local_ip if endpoint_ip is None else endpoint_ip
        self.sgw_ip = sgw_ip
        self.tcp_port = tcp_port
        self.cert = cert
        self.key = key
        self.client_ca = client_ca
        self.listen_mapping = listen_mapping
        self.mapping_port = mapping_port
        self.interface = interface
        self.capture = Path(capture) if capture is not None else None
        self.probe = probe
        self.receive_dir = Path(receive_dir) if receive_dir is not None else MANIFEST_DIR
        self.files_received = 0
        self.on_file_received = on_file_received
        self.on_status_received = on_status_received
        self.receive_lock = threading.Lock()
        self.capture_process = None
        self.capture_worker = None
        self.probe_worker = None
        self.tls_context = None
        self.stop_event = threading.Event()
        self.listener = None
        self.worker = None
        self.mapping_listener = None
        self.mapping_worker = None
        self.connections = set()
        self.handlers = set()
        self.lock = threading.Lock()

    def start(self):
        """Bind all listeners before reporting success; clean up on partial failure."""
        try:
            if bool(self.cert) != bool(self.key):
                raise ValueError("certificate and key must be provided together")
            if self.client_ca and not self.cert:
                raise ValueError("client CA requires a certificate and key")
            if self.cert:
                self.tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                self.tls_context.load_cert_chain(self.cert, self.key)
                if self.client_ca:
                    self.tls_context.load_verify_locations(cafile=self.client_ca)
                    self.tls_context.verify_mode = ssl.CERT_REQUIRED
                self.tls_context.set_alpn_protocols(["http/1.1"])

                def report_server_name(connection, name, context):
                    self.report(f"TLS server name (SNI): {name or 'none'}")

                self.tls_context.set_servername_callback(report_server_name)
            self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.listener.bind((self.endpoint_ip, self.tcp_port))
            self.listener.listen(10)
            self.listener.settimeout(0.5)
            if self.listen_mapping:
                self.mapping_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.mapping_listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.mapping_listener.bind((self.local_ip, self.mapping_port))
                self.mapping_listener.listen(10)
                self.mapping_listener.settimeout(0.5)
            if self.capture is not None:
                if not shutil.which("tcpdump"):
                    raise OSError("tcpdump not found; install it before starting the SGW responder")
                capture_filter = f"arp or (host {self.sgw_ip} and (udp port 13400 or tcp))"
                with self.capture.open("xb") as capture_file:
                    set_file_owner(capture_file)
                    self.capture_process = subprocess.Popen(
                        ["tcpdump", "-i", self.interface, "-nn", "-s", "0", "-U", "-w", "-", capture_filter],
                        stdout=capture_file,
                    )
                try:
                    result = self.capture_process.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
                else:
                    raise OSError(f"tcpdump exited during startup with code {result}")
            self.worker = threading.Thread(target=self._serve, args=(self.listener, self._observe),
                                           name="tbm-sgw-tcp", daemon=True)
            self.worker.start()
            if self.mapping_listener:
                self.mapping_worker = threading.Thread(target=self._serve,
                    args=(self.mapping_listener, self._observe_mapping), name="tbm-sgw-mapping", daemon=True)
                self.mapping_worker.start()
        except Exception:
            self.stop()
            raise
        if self.tls_context:
            self.report(f"TLS listener ready on {self.endpoint_ip}:{self.tcp_port}")
        else:
            self.report(f"TCP file receiver ready on {self.endpoint_ip}:{self.tcp_port}; "
                        f"saving to {self.receive_dir}")
        if self.mapping_listener:
            self.report(f"Mapping observation listener ready on {self.local_ip}:{self.mapping_port}")
        if self.capture is not None:
            self.report(f"SGW network capture: {self.capture}")
            process = self.capture_process
            self.capture_worker = threading.Thread(target=self._watch_capture, args=(process,),
                                                   name="tbm-sgw-capture", daemon=True)
            self.capture_worker.start()
        if self.probe:
            self.probe_worker = threading.Thread(target=self._probe_ports, name="tbm-sgw-probe", daemon=True)
            self.probe_worker.start()

    def _watch_capture(self, process):
        result = process.wait()
        if not self.stop_event.is_set():
            self.report(f"ERROR SGW network capture stopped unexpectedly with code {result}")

    def _probe_ports(self):
        for target_port in (13400, 2100, 443):
            if self.stop_event.is_set():
                break
            self._probe_port(target_port)

    def _probe_port(self, target_port):
        try:
            with socket.create_connection((self.sgw_ip, target_port), timeout=3,
                                          source_address=(self.local_ip, 0)):
                self.report(f"TCP probe {self.sgw_ip}:{target_port}: connected (protocol not tested)")
        except OSError as exc:
            self.report(f"TCP probe {self.sgw_ip}:{target_port}: failed: {exc}")

    def _serve(self, listener, handler):
        while not self.stop_event.is_set():
            try:
                connection, peer = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self.lock:
                if self.stop_event.is_set():
                    connection.close()
                    break
                self.connections.add(connection)
                worker = threading.Thread(target=self._handle_connection,
                                          args=(handler, connection, peer), daemon=True)
                self.handlers.add(worker)
                worker.start()

    def _handle_connection(self, handler, connection, peer):
        try:
            handler(connection, peer)
        finally:
            with self.lock:
                self.handlers.discard(threading.current_thread())

    def _observe(self, connection, peer):
        active = connection
        try:
            with connection:
                if peer[0] != self.sgw_ip:
                    self.report(f"TCP observation rejected unexpected peer {peer[0]}")
                    return
                connection.settimeout(10)
                if self.tls_context:
                    active = self.tls_context.wrap_socket(connection, server_side=True,
                                                          do_handshake_on_connect=False)
                    with self.lock:
                        self.connections.discard(connection)
                        if self.stop_event.is_set():
                            active.close()
                            return
                        self.connections.add(active)
                    with active:
                        active.do_handshake()
                        self.report(f"TLS established from {peer[0]}:{peer[1]}: {active.version()}, "
                                    f"cipher={active.cipher()[0]}, ALPN={active.selected_alpn_protocol()}")
                        if self.on_file_received is not None:
                            self._receive_file(active)
                            if not self.stop_event.is_set():
                                active.unwrap().close()
                        else:
                            self._observe_http(active)
                    return
                self.report(f"TCP 3-way handshake complete with {peer[0]}:{peer[1]}; waiting for file")
                self._receive_file(connection)
        except (OSError, ValueError) as exc:
            if not self.stop_event.is_set():
                label = "TLS handshake or read failed" if self.tls_context else "ERROR TCP file reception failed"
                self.report(f"{label}: {exc}")
        finally:
            with self.lock:
                self.connections.discard(connection)
                self.connections.discard(active)

    def _receive_file(self, connection):
        control = self.on_file_received is not None and self.files_received >= 2
        acquired = self.receive_lock.acquire(timeout=10) if control else self.receive_lock.acquire(blocking=False)
        if not acquired:
            self.report("ERROR receiver busy; send messages sequentially and wait for TBM to close each connection")
            return
        try:
            if self.on_file_received is not None and self.files_received >= 2:
                if self.on_status_received is None:
                    self.report("SGW manifest pair already received; ignoring additional connection")
                else:
                    self.on_status_received(receive_json(connection, self.stop_event))
                return
            self._receive_one_file(connection)
        finally:
            self.receive_lock.release()

    def _receive_one_file(self, connection):
        connection.settimeout(1)
        temporary_path = None
        deadline = time.monotonic() + MANIFEST_TIMEOUT_SECONDS

        def receive():
            while not self.stop_event.is_set():
                if time.monotonic() >= deadline:
                    raise TimeoutError("Manifest receive deadline exceeded")
                try:
                    return connection.recv(65536)
                except socket.timeout:
                    continue
            return b""

        try:
            while not self.stop_event.is_set():
                chunk = receive()
                if not chunk:
                    if not self.stop_event.is_set():
                        self.report("TCP peer closed without sending file data")
                    return
                if self.files_received == 0:
                    file_name = "hw-manifest"
                else:
                    file_name = "sw-manifest"
                
                ensure_output_dir(self.receive_dir)
                with tempfile.NamedTemporaryFile(
                    mode="wb", prefix=f"{file_name}-", suffix=".part", dir=self.receive_dir, delete=False
                ) as output:
                    temporary_path = Path(output.name)
                    set_file_owner(output)
                    size = 0
                    while not self.stop_event.is_set():
                        size += len(chunk)
                        if size > MAX_MANIFEST_BYTES:
                            raise ValueError("Manifest exceeds 16 MiB receive limit")
                        output.write(chunk)
                        chunk = receive()
                        if not chunk:
                            break
                    if self.stop_event.is_set():
                        return
                final_path = self.receive_dir / f"{file_name}.bin"
                os.replace(temporary_path, final_path)
                if self.on_file_received is not None:
                    self.on_file_received(file_name, final_path)
                self.files_received += 1
                self.report(f"TCP file received [{file_name}]: {final_path} ({size} bytes); no acknowledgement sent")
                return
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError as exc:
                    self.report(f"ERROR removing temporary TCP file {temporary_path}: {exc}")

    def _observe_http(self, connection):
        request = b""
        while b"\r\n\r\n" not in request and len(request) < 16384:
            chunk = connection.recv(min(4096, 16384 - len(request)))
            if not chunk:
                break
            request += chunk
        parts = request.split(b"\n", 1)[0].strip().split()
        if len(parts) == 3 and parts[2].startswith(b"HTTP/"):
            method = parts[0].decode("ascii", "replace")[:32]
            path = parts[1].split(b"?", 1)[0].decode("ascii", "replace")[:512]
            self.report(f"HTTP request received: method={method} path={path}; query and headers omitted")
            connection.sendall(b"HTTP/1.1 501 Not Implemented\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        elif request:
            self.report(f"TLS application data received ({len(request)} bytes); not an HTTP/1 request line")
        else:
            self.report("TLS peer closed without sending application data")

    def _observe_mapping(self, connection, peer):
        try:
            with connection:
                if peer[0] != self.sgw_ip:
                    self.report(f"Mapping listener rejected unexpected peer {peer[0]}")
                    return
                self.report(f"Mapping TCP connection accepted from {peer[0]}:{peer[1]}")
                connection.settimeout(10)
                data = connection.recv(4096)
                self.report(f"Mapping peer sent {len(data)} bytes; no protocol response was sent")
        except OSError as exc:
            if not self.stop_event.is_set():
                self.report(f"Mapping read ended: {exc}")
        finally:
            with self.lock:
                self.connections.discard(connection)

    def stop(self):
        """Close active connections and stop TCP workers."""
        self.stop_event.set()
        if self.listener is not None:
            self.listener.close()
        if self.mapping_listener is not None:
            self.mapping_listener.close()
        with self.lock:
            connections = tuple(self.connections)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
        if self.capture_process is not None:
            if self.capture_process.poll() is None:
                self.capture_process.terminate()
            try:
                self.capture_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.capture_process.kill()
                self.capture_process.wait()
            self.capture_process = None
        if self.capture_worker is not None:
            self.capture_worker.join(timeout=2)
            self.capture_worker = None
        if self.probe_worker is not None:
            self.probe_worker.join(timeout=4)
            self.probe_worker = None
        if self.worker is not None:
            self.worker.join(timeout=2)
            self.worker = None
        if self.mapping_worker is not None:
            self.mapping_worker.join(timeout=2)
            self.mapping_worker = None
        with self.lock:
            handlers = tuple(self.handlers)
        for handler in handlers:
            handler.join(timeout=2)
            if handler.is_alive():
                self.report("ERROR SGW connection handler did not stop")