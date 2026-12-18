"""Single TBM launcher for Ethernet, simulation, and DoIP checks."""

import argparse
import ipaddress
import os
import time

from tbm.output_paths import LOG_DIR, MANIFEST_DIR, ensure_output_dir


def port(value):
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("port must be an integer") from exc
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return number


def prepare_network(args):
    if args.skip_network_setup:
        return
    from tbm import network_setup

    if not network_setup.is_raspberry_pi():
        return
    
    # Build custom IP addresses if provided
    local_ip = None
    sgw_ip = None
    
    if args.local_ip:
        local_ip = f"{args.local_ip}/24"
    if args.sgw_ip:
        sgw_ip = str(args.sgw_ip)
    
    network_setup.configure_network(
        lambda message: print(f"[NETWORK] {message}", flush=True),
        local_ip=local_ip,
        sgw_ip=sgw_ip
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Launch TBM software")
    parser.add_argument("--mode", choices=("ethernet", "linux", "windows", "doip-check"),
                        default="ethernet", help="TBM operation mode")
    parser.add_argument("--doip-ip", type=ipaddress.IPv4Address,
                        help="target IPv4 address for --mode doip-check")
    parser.add_argument("--simulate-transfer", action="store_true",
                        help="skip actual SGW firmware transfer")
    parser.add_argument("--confirm-sgw-reset", action="store_true",
                        help="clear transfer recovery lock after manually resetting SGW to idle")
    parser.add_argument("--skip-network-setup", action="store_true",
                        help="skip automatic Raspberry Pi SGW network configuration")
    parser.add_argument("--sgw-responder", "--sgw-network", dest="sgw_responder", action="store_true",
                        help="enable a separate tcpdump capture; manifest receiver is always enabled")
    parser.add_argument("--local-ip", type=ipaddress.IPv4Address,
                        help="TBM local address for TCP reception and SGW transfers (default: 192.168.4.35)")
    parser.add_argument("--endpoint-ip", type=ipaddress.IPv4Address,
                        help="TBM TCP listener address (default: --local-ip)")
    parser.add_argument("--sgw-ip", type=ipaddress.IPv4Address,
                        help="expected SGW TCP peer (default: 192.168.4.112)")
    parser.add_argument("--tcp-only", action="store_true",
                        help="receive raw files over TCP without TLS (the responder default)")
    parser.add_argument("--interface", help="interface for SGW diagnostic capture (default: eth0)")
    parser.add_argument("--capture", help="new SGW network capture path")
    parser.add_argument("--cert", help="PEM server certificate including any required chain")
    parser.add_argument("--key", help="PEM server private key")
    parser.add_argument("--client-ca", help="PEM CA bundle; require and verify a client certificate")
    parser.add_argument("--tls-port", type=port, help="TCP/TLS listener port (default: 5000)")
    parser.add_argument("--sgw-transfer-port", type=port,
                        help="SGW listening port for campaign JSON and package files (default: 5001)")
    parser.add_argument("--listen-mapping", action="store_true", help="observe incoming TCP on port 2100")
    parser.add_argument("--probe", action="store_true", help="actively probe SGW TCP ports 13400, 2100 and 443")
    args = parser.parse_args(argv)
    network_options = (args.local_ip, args.endpoint_ip, args.sgw_ip, args.tcp_only,
                       args.interface, args.capture, args.cert, args.key, args.client_ca,
                       args.tls_port, args.sgw_transfer_port, args.listen_mapping, args.probe)
    if args.mode == "doip-check":
        if args.simulate_transfer or args.confirm_sgw_reset or args.sgw_responder or any(network_options):
            parser.error("--mode doip-check only accepts --doip-ip and --skip-network-setup")
        try:
            prepare_network(args)
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"ERROR SGW network setup failed: {exc}")
            return 1
        from tbm.sgw_com import SGW_IP, check_doip_connection

        try:
            return 0 if check_doip_connection(str(args.doip_ip or SGW_IP)) else 1
        except RuntimeError as exc:
            print(f"ERROR: {exc}")
            return 1
    if args.doip_ip:
        parser.error("--doip-ip requires --mode doip-check")
    if bool(args.cert) != bool(args.key):
        parser.error("--cert and --key must be provided together")
    if args.client_ca and not args.cert:
        parser.error("--client-ca requires --cert and --key")
    if args.tcp_only and args.cert:
        parser.error("--tcp-only cannot be combined with --cert or --key")
    try:
        prepare_network(args)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR SGW network setup failed: {exc}")
        return 1
    from tbm import server_com
    from tbm.tbm_monitor import TbmMonitor

    monitor = TbmMonitor("TBM")
    server_com.initialize(monitor, simulate_transfer=args.simulate_transfer or args.mode != "ethernet")
    if args.confirm_sgw_reset:
        server_com.package_transfer.confirm_reset()
    try:
        from tbm.sgw_responder import LOCAL_IP, SGW_IP, TCP_PORT, SgwResponder
        server_com.package_transfer.sgw_ip = str(args.sgw_ip or SGW_IP)
        server_com.package_transfer.local_ip = str(args.local_ip or LOCAL_IP)
        server_com.package_transfer.port = args.sgw_transfer_port or 5001

        if args.capture:
            capture = args.capture
        elif args.sgw_responder:
            ensure_output_dir(LOG_DIR)
            capture = LOG_DIR / f"sgw-network-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.pcap"
        else:
            capture = None
        responder = SgwResponder(
            lambda message: monitor.log("SGW", message),
            local_ip=str(args.local_ip or LOCAL_IP),
            endpoint_ip=str(args.endpoint_ip or args.local_ip or LOCAL_IP),
            sgw_ip=str(args.sgw_ip or SGW_IP),
            tcp_port=args.tls_port if args.tls_port is not None else TCP_PORT,
            cert=args.cert, key=args.key, client_ca=args.client_ca,
            listen_mapping=args.listen_mapping, interface=args.interface or "eth0",
            capture=capture, probe=args.probe, receive_dir=MANIFEST_DIR,
            on_file_received=server_com.receive_manifest,
            on_status_received=server_com.package_transfer.handle_status,
        )
        responder.start()
        monitor.shutdown_callbacks.append(responder.stop)
    except (ImportError, OSError, ValueError) as exc:
        monitor.log("TBM", f"ERROR SGW responder failed to start: {exc}")
        try:
            for path in monitor.save_default():
                print("Saved:", path)
        except (OSError, ValueError) as save_error:
            monitor.log("TBM", f"ERROR saving startup log: {save_error}")
        return 1
    try:
        monitor.run(server_com.connection_loop)
    finally:
        responder.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())