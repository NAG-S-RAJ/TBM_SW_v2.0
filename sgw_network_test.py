"""Isolated-lab TCP and TLS observation tool for an SGW."""

import argparse
import ipaddress
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path


def log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def ipv4(value):
    try:
        return str(ipaddress.IPv4Address(value))
    except ipaddress.AddressValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def port(value):
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("port must be an integer") from exc
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return number


def create_listener(address, listen_port):
    """Bind a reusable IPv4 TCP listener; the OS network stack owns TCP handshakes."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((address, listen_port))
        listener.listen(10)
        listener.settimeout(0.5)
        return listener
    except Exception:
        listener.close()
        raise


def handle_tcp_observation(connection, peer, expected_ip):
    with connection:
        if peer[0] != expected_ip:
            log(f"TCP observation rejected unexpected peer {peer[0]}")
            return
        # accept() returns only after the OS completes the TCP handshake and sends SYN-ACK.
        log(f"TCP 3-way handshake complete with {peer[0]}:{peer[1]}; "
            "kernel sent SYN-ACK; TLS is not enabled")
        connection.settimeout(10)
        try:
            data = b""
            while len(data) < 6:
                chunk = connection.recv(6 - len(data))
                if not chunk:
                    break
                data += chunk
            if len(data) >= 6 and data[0] == 0x16 and data[5] == 0x01:
                log("Received data consistent with a TLS ClientHello; no TLS response was sent")
            elif data:
                log(f"TCP application data received ({len(data)} bytes inspected); no response was sent")
            else:
                log("TCP peer closed without sending application data")
        except OSError as exc:
            log(f"TCP observation ended: {exc}")


def handle_tls(connection, context, peer, expected_ip):
    if peer[0] != expected_ip:
        log(f"TLS rejected unexpected peer {peer[0]}")
        connection.close()
        return
    try:
        connection.settimeout(10)
        with context.wrap_socket(connection, server_side=True) as secure:
            log(f"TLS established from {peer[0]}:{peer[1]}: {secure.version()}, "
                f"cipher={secure.cipher()[0]}, ALPN={secure.selected_alpn_protocol()}")
            request = b""
            while b"\r\n\r\n" not in request and len(request) < 16384:
                chunk = secure.recv(min(4096, 16384 - len(request)))
                if not chunk:
                    break
                request += chunk
            line = request.split(b"\n", 1)[0].strip()
            parts = line.split()
            if len(parts) == 3 and parts[2].startswith(b"HTTP/"):
                method = parts[0].decode("ascii", "replace")[:32]
                path = parts[1].split(b"?", 1)[0].decode("ascii", "replace")[:512]
                log(f"HTTP request received: method={method} path={path}; query and headers omitted")
                secure.sendall(b"HTTP/1.1 501 Not Implemented\r\nContent-Length: 0\r\n"
                               b"Connection: close\r\n\r\n")
            elif request:
                log(f"TLS application data received ({len(request)} bytes); not an HTTP/1 request line")
            else:
                log("TLS peer closed without sending application data")
    except (OSError, ssl.SSLError) as exc:
        log(f"TLS handshake or read failed from {peer[0]}:{peer[1]}: {exc}")
    finally:
        connection.close()


def handle_mapping(connection, peer, expected_ip):
    with connection:
        if peer[0] != expected_ip:
            log(f"Mapping listener rejected unexpected peer {peer[0]}")
            return
        log(f"Mapping TCP connection accepted from {peer[0]}:{peer[1]}")
        connection.settimeout(10)
        try:
            data = connection.recv(4096)
            log(f"Mapping peer sent {len(data)} bytes; no protocol response was sent")
        except OSError as exc:
            log(f"Mapping read ended: {exc}")


def serve(listener, handler, stop):
    while not stop.is_set():
        try:
            connection, peer = listener.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        threading.Thread(target=handler, args=(connection, peer), daemon=True).start()


def probe(address, source, target_port):
    try:
        with socket.create_connection((address, target_port), timeout=3,
                                      source_address=(source, 0)):
            log(f"TCP probe {address}:{target_port}: connected (protocol not tested)")
    except OSError as exc:
        log(f"TCP probe {address}:{target_port}: failed: {exc}")


class NetworkArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, raise_errors=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.raise_errors = raise_errors

    def error(self, message):
        if self.raise_errors:
            raise RuntimeError(message)
        super().error(message)


def parser(raise_errors=False):
    command = NetworkArgumentParser(
        description="Observe SGW TCP and TLS on an isolated test network.",
        epilog="DoIP routing activation, ECU mapping and the FMA API are not implemented.",
        raise_errors=raise_errors,
    )
    command.add_argument("--interface", default="eth0")
    command.add_argument("--local-ip", type=ipv4, default="192.168.4.35")
    command.add_argument("--sgw-ip", type=ipv4, default="192.168.4.112")
    command.add_argument("--capture", default="sgw-network-test.pcap")
    command.add_argument("--cert", help="PEM server certificate including any required chain")
    command.add_argument("--key", help="PEM server private key")
    command.add_argument("--client-ca", help="PEM CA bundle; require and verify a client certificate")
    command.add_argument("--tls-port", type=port, default=443)
    command.add_argument("--endpoint-ip", type=ipv4,
                         help="local address for TCP or TLS listener (default: local IP)")
    command.add_argument("--tcp-only", action="store_true",
                         help="observe TCP and TLS ClientHello without completing TLS")
    command.add_argument("--listen-mapping", action="store_true",
                         help="accept incoming TCP on port 2100 without implementing the protocol")
    command.add_argument("--probe", action="store_true",
                         help="actively connect to SGW TCP ports 13400, 2100 and 443")
    return command


def main(argv=None, stop_event=None):
    """Run optional TCP/TLS listeners and packet capture until interrupted or stopped."""
    command = parser(raise_errors=stop_event is not None)
    args = command.parse_args(argv)
    if bool(args.cert) != bool(args.key):
        command.error("--cert and --key must be provided together")
    if args.client_ca and not args.cert:
        command.error("--client-ca requires --cert and --key")
    if args.tcp_only and args.cert:
        command.error("--tcp-only cannot be combined with --cert or --key")
    if os.name != "posix" or not hasattr(os, "geteuid"):
        command.error("this tool requires Linux with tcpdump")
    if os.geteuid() != 0:
        command.error("run as root (sudo) to bind privileged TCP ports and capture traffic")
    if not shutil.which("tcpdump"):
        command.error("tcpdump not found; install it before running this tool")
    capture = Path(args.capture)
    if capture.exists():
        command.error(f"capture already exists: {capture}; choose a new --capture path")

    processes = []
    listeners = []
    stop = stop_event if stop_event is not None else threading.Event()
    endpoint_ip = args.endpoint_ip or args.local_ip
    try:
        if args.tcp_only:
            # The endpoint IP must be assigned/routed to this host for the kernel listener to answer.
            listener = create_listener(endpoint_ip, args.tls_port)  # OS TCP stack sends SYN-ACK for this listening socket.
            listeners.append(listener)
            threading.Thread(target=serve, args=(listener, lambda connection, peer:
                             handle_tcp_observation(connection, peer, args.sgw_ip), stop),
                             daemon=True).start()
            log(f"TCP-only listener ready on {endpoint_ip}:{args.tls_port}; TLS will not complete")
        elif args.cert:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(args.cert, args.key)
            if args.client_ca:
                context.load_verify_locations(cafile=args.client_ca)
                context.verify_mode = ssl.CERT_REQUIRED
            context.set_alpn_protocols(["http/1.1"])
            context.set_servername_callback(lambda connection, name, ssl_context:
                                            log(f"TLS server name (SNI): {name or 'none'}"))
            listener = create_listener(endpoint_ip, args.tls_port)
            listeners.append(listener)
            threading.Thread(target=serve, args=(listener, lambda connection, peer:
                             handle_tls(connection, context, peer, args.sgw_ip), stop),
                             daemon=True).start()
            log(f"TLS listener ready on {endpoint_ip}:{args.tls_port}")
        else:
            log("No TLS listener: provide --cert and --key to accept TLS")

        if args.listen_mapping:
            listener = create_listener(args.local_ip, 2100)
            listeners.append(listener)
            threading.Thread(target=serve, args=(listener, lambda connection, peer:
                             handle_mapping(connection, peer, args.sgw_ip), stop),
                             daemon=True).start()
            log(f"Mapping observation listener ready on {args.local_ip}:2100")

        capture_command = ["tcpdump", "-i", args.interface, "-nn", "-s", "0", "-U", "-w",
                           "-", "arp or (host " + args.sgw_ip +
                           " and (udp port 13400 or tcp))"]
        with capture.open("xb") as capture_file:
            processes.append(("tcpdump", subprocess.Popen(capture_command, stdout=capture_file)))
        log(f"Capture: {capture}")
        log("Capture must start successfully; watch for error messages.")
        stop.wait(1)
        for name, process in processes:
            if process.poll() is not None:
                raise RuntimeError(f"{name} exited with code {process.returncode}")
        if args.probe:
            for target_port in (13400, 2100, 443):
                probe(args.sgw_ip, args.local_ip, target_port)
        log("Waiting for SGW traffic; press Ctrl+C to stop.")
        while not stop.wait(0.5):
            for name, process in processes:
                if process.poll() is not None:
                    raise RuntimeError(f"{name} exited with code {process.returncode}")
    except KeyboardInterrupt:
        log("Stopping")
    except (OSError, RuntimeError) as exc:
        log(f"ERROR: {exc}")
        return 1
    finally:
        if stop_event is None:
            stop.set()
        for listener in listeners:
            listener.close()
        for _, process in reversed(processes):
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        log(f"Capture location: {capture}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())