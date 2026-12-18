# TBM Software

`run.py` is the single TBM entry point. The `tbm/` folder contains the runtime
modules, organized by responsibility:

| File | Responsibility |
| --- | --- |
| `tbm/server_com.py` | Manifest-gated VIN identity, server registration, campaigns, downloads and progress |
| `tbm/sgw_com.py` | SGW connectivity checks and HTTP firmware transfer |
| `tbm/sgw_responder.py` | Sequential TCP/TLS manifest reception, SGW status reports and optional capture |
| `tbm/campaign_control.py` | Campaign workers, cancellation and downloads |
| `tbm/tbm_monitor.py` | TBM logging, WebSocket monitoring and packet capture |
| `tbm/output_paths.py` | Output folders and sudo-user ownership |
| `tbm/sgw_decoder.py` | Captured Ethernet and diagnostic protocol decoding |
| `tbm/manifest_decoder.py` | Standalone fixed-offset HW/SW manifest decoder |
| `tbm/proxy_auth.py` | Windows proxy authentication |
| `sgw_network_test.py` | Standalone SGW TCP and TLS diagnostic |

The inventory-capable server code is in `FOTA_Server/FOTA_Server_v3.0`.

## Decode Manifest Files

From this directory, run the standalone decoder (standard library only):

```powershell
python .\tbm\manifest_decoder.py ..\..\FOTA_Logs\hw-manifest.bin ..\..\FOTA_Logs\sw-manifest.bin
```

Both file paths are required and can point to any manifest pair. Output is JSON
with each field's offset, length, hexadecimal bytes, and Windows-1252 ANSI text.
Offsets are zero-based; lengths are bytes. Padding (`*`, spaces, and NULs) is
preserved. JSON escapes control and non-ASCII characters, so `00 CB` appears as
`"\u0000\u00cb"`, not a numeric ECU ID. The proxi field is decoded as ANSI,
not UTF-16. Missing/truncated files and undefined Windows-1252 bytes produce an
error and a nonzero exit status without partial JSON output.

| Manifest | Field | Offset | Length |
| --- | --- | --- | --- |
| HW | VIN | 6 | 32 |
| HW | ECU ID | 43 | 2 |
| HW | SGW serial number | 45 | 15 |
| HW | HW part number | 60 | 46 |
| SW | SGW SCOMO ID | 6 | 33 |
| SW | Unified SW part number | 39 | 57 |
| SW | Proxi model year | 96 | 8 |

## Raspberry Pi Setup

Run the following commands from the `TBM_SW` directory on the Pi. Create an
environment and install the TBM dependencies:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Install `tcpdump` for Ethernet capture. `python3-tk` is needed for the monitor
window when using a desktop; without a display or Tkinter the monitor uses the
terminal. The Pi also needs network access to the configured FOTA server and a
wired connection to the SGW.

## Run The TBM

Start the Ethernet TBM with its TCP manifest receiver:

```sh
sudo .venv/bin/python run.py
```

On Raspberry Pi, startup configures the SGW network as described below; use
`--skip-network-setup` to leave it unchanged. The receiver's TCP listener
addresses must already be assigned to the host (see the network section below).
The monitor starts packet capture, but no server connection or registration
occurs until the SGW has sent and the TBM has decoded both manifests:

1. The SGW opens a TCP connection and sends the HW manifest, then closes its
   sending side.
2. The SGW opens a second TCP connection and sends the SW manifest, then closes
   its sending side.
3. TBM decodes all fields listed above and logs their hexadecimal and ANSI values.
4. TBM registers with the VIN at HW offset 6, length 32. Only trailing spaces
   and NUL padding are removed; the VIN must otherwise be nonempty ASCII letters
   and digits. It is not shortened to 17 characters.

**No VIN is generated in any mode.** Files already on disk are not loaded at
startup. Empty, failed, or invalid transfers do not advance the expected file
type or unlock registration; retry the same file before sending the next one.
Only one file may be transferred at a time. Once the pair is accepted, further
manifest connections are ignored for that process session. Server reconnects
reuse its decoded identity; restart the process to receive a different pair.
Registration, authentication, and heartbeats all use this same manifest VIN.
TBM connects to `wss://fota-server-v3-0.onrender.com/ws`.
After approval, TBM sends `{"type":"heartbeat","vin":"<manifest VIN>"}`
every 30 seconds. Inventory is sent during registration, not in heartbeats.
SGW/SPAAK software-version fields are no longer sent or configured.
The decoded fields are also available in `monitor.manifests`. Registration sends
`type: "register_request"`, `vin`, and an `inventory` object containing the six
remaining manifest fields. Each field includes `offset`, `length`, `hex`, and
`ansi`; padding and control bytes are preserved in JSON. Reconnecting resends
the inventory with the same VIN. Existing authentication/approval is unchanged.
Deploy the updated v3 server to store inventory, and use the v3 dashboard's
Vehicles list to open a VIN's **Inventory details** page.

Execute queues a campaign even if this TBM is already connected. The server
waits for the next heartbeat, verifies that its VIN matches the authenticated
connection and queued campaign, then sends the campaign. No reconnect is needed.
Scheduled execution and retries use the same VIN-only match. Other inventory
parameters are still reported but are not compared or required for dispatch.

Package campaigns contain `package_name` (the selected GitHub folder name) and
`target_ecu` (`SGW`, `SPAAK`, or `BOTH`). Provision these nonempty files locally:

```text
FOTA_DEMO/
  TBM_SW/
    TBM_SW_v2.0/
    Packages/
      <package_name>/
        vsp.bin
        dp.bin
        sig.bin
```

`Packages` is inside `TBM_SW`, beside `TBM_SW_v2.0`. The campaign's `package_name`
must match the subfolder name. GitHub lists folder names only; TBM does not
download the package. All three files are validated before acknowledgement or
transfer. Missing folders or files fail the campaign before TBM contacts SGW.

TBM binds its client to `192.168.4.35` with an ephemeral source port and connects
to the SGW listener `192.168.4.112:5001` (`--sgw-ip` and `--sgw-transfer-port`
override the destination). It opens and closes **four separate TCP connections**:

1. Campaign JSON: a 4-byte unsigned big-endian UTF-8 byte length, then JSON:
   `{"type":"campaign_available","campaignAvailable":true,"vspUrl":"tcp://192.168.4.112:5001/vsp.bin","dpUrl":"tcp://192.168.4.112:5001/dp.bin","signatureFileName":"sig.bin"}`.
2. Raw `vsp.bin`.
3. Raw `dp.bin`.
4. Raw `sig.bin`.

The first connection sends a JSON message, **not a JSON file**.
After it closes, TBM requires both **120 seconds** and a valid VSP request.
SGW sends `{"type":"file_request","file":"vsp.bin"}` on a new connection to
TBM port 5000, using the same four-byte big-endian JSON framing. An early VSP
request is remembered but never bypasses the delay.

After receiving, opening, verifying, and closing VSP, SGW sends
`{"type":"file_ack","file":"vsp.bin","ok":true,"erc":0}` on a new framed
connection. Only then may SGW request `dp.bin`. DP and `sig.bin` each require
their own request, separate raw TBM-to-SGW connection, and positive verification
ACK. Negative ACK/nonzero ERC stops the flow. Duplicate accepted messages are
idempotent; premature/out-of-order messages are rejected, not treated as ACKs.
SGW must wait for TBM to close each callback connection before sending the next.
Requests, verification ACKs, installation reports, and each file transfer have
600-second deadlines. Cancellation remains active throughout.
Each socket `sendall` call contains at most **256 bytes**, including framed JSON
and raw file data; the final chunk can be shorter. TCP can combine or split
these writes, so this is not a TCP packet-size guarantee or a rate limit.

The URLs identify the SGW receiving endpoint, not a TBM download server.
File connections have **no length prefix**; EOF delimits each file, in that
fixed order. No start-install message or installation time is sent by this flow.

After the manifest pair, SGW reports to the existing TBM `192.168.4.35:5000`
listener, one length-prefixed UTF-8 JSON frame per connection:

```json
{"type":"campaign_status","status":"installed","erc":0}
```

The agreed temporary statuses are `received`, `installing`, `installed`, and
`failed`; `erc` is an unsigned 32-bit integer. Extra fields are preserved.
Optional `campaign_id` must match; without it, reports are attributed to the
sole active campaign, so include it to protect against stale reports. Receivers
accumulate fragmented reads; invalid/truncated/oversized frames are rejected.
The TBM relays the unchanged report to the server. Only `installed` with ERC 0
completes installation, and only after all three verification ACKs.
`failed` or any nonzero ERC fails the campaign without an unsafe automatic resend.
Acknowledgement alone never completes installation.
The worker waits for a terminal report or cancellation/watchdog timeout.
Package simulation skips physical transfer but never bypasses file-verification
requirements or produces a successful installation.
The SQLite journal/outbox at `TBM_SW/State/campaigns.sqlite3` persists reports
across disconnects/restarts; reports are deleted only after a server `report_ack`.
Cloud messages carry a unique `message_id` and server-issued `attempt_id`.
The server acknowledges duplicates/stale attempts without applying them again.

Missing package folder/file, empty/unreadable file, invalid path, and changed
file produce specific error codes; no SGW connection is opened if precheck fails.
Initial connection failures receive two bounded backoff retries. Only failures
known to precede SGW contact are eligible for configured server retries.
After JSON/partial transfer, timeout, rejection, cancellation, or interruption,
TBM records a recovery lock and blocks further transfers. Stop cannot abort SGW.
Manually reset/verify SGW is idle, then restart TBM with `--confirm-sgw-reset`;
never use this flag without the physical reset/verification. Recreate/re-execute
the campaign as appropriate. No SGW reset or status-query wire command is invented.
Do not delete the state database to bypass recovery or lose pending reports.

Manifest reception is bounded to 60 seconds and 16 MiB per file. Network preflight
refuses other active profiles without terminating shared DHCP/Wi-Fi processes.

Following approval, idle heartbeats receive the server's no-campaign indication.
After five idle minutes, TBM sends one framed `campaign_available` message with
`campaignAvailable:false` and all three URL/filename strings empty. It is not
sent immediately on approval or repeatedly every heartbeat. Activity resets the
timer; failed notices are logged and retried on subsequent idle heartbeats.
Recovery locks also block idle notices, so JSON cannot be mistaken for an
unfinished raw-file transfer by SGW.
Existing firmware-based campaigns retain their original transfer behavior.

An unregistered
device must be approved from the dashboard before it appears as connected and
can receive campaigns. Stop using the monitor's Stop action or `Ctrl+C` in
terminal mode. The monitor automatically saves its log and capture in
`../Logs` beside `TBM_SW`; if capture is unavailable, it still saves the log. When the TBM
is started with `sudo`, newly created output files and folders are assigned to
the invoking user using `SUDO_UID` and `SUDO_GID`. Existing folders and files
are not re-owned. When launched as root without sudo, outputs remain root-owned.
Packet capture may require elevated privileges.

The desktop monitor shows live server and capture status, SGW packet count and
uptime. The full-width search bar filters the most recent 5,000 log entries in
real-time; search does not remove entries from the saved log or stop forwarding them.

`--mode linux` and `--mode windows` still require SGW manifests but
skip firmware transfer. `--simulate-transfer` also skips transfer in Ethernet
mode. Package simulation still requires local files and waits for real SGW
reports; it never synthesizes installation success. Legacy simulated firmware
progress/completion does not confirm an ECU update.
`--mode doip-check` remains a standalone diagnostic and does not register with
the server or receive manifests.

On Windows, create/install the environment with `py -m venv .venv` and
`.venv\Scripts\python.exe -m pip install -r requirements.txt`, then run:

```powershell
.\.venv\Scripts\python.exe run.py --mode windows
```

Windows packet capture requires Wireshark/Npcap with `dumpcap` and `tshark`.
`WIRESHARK_DIR` can point to the Wireshark installation directory. The monitor
uses `CAPTURE_INTERFACE` and `SGW_MAC` environment variables when they are set;
their defaults are `eth0` on Linux or `Ethernet` on Windows, and
`ec:fa:03:00:cb:11` respectively.

## TBM TCP Receiver

Use an isolated, authorized test network. The examples below assume the Pi's
SGW-facing interface is `eth0`, the SGW is `192.168.4.112` with MAC
`ec:fa:03:00:cb:11`, and the Pi's local address is `192.168.4.35` on a `/24`
network. Confirm these values and the network prefix for your lab before making
changes; the commands do not configure the SGW itself.

On Raspberry Pi, every `run.py` startup automatically configures the
NetworkManager profile `Wired connection 1` for `eth0`: manual IPv4
`192.168.4.35/24` and cloned MAC `ec:fa:03:00:c6:11`. **This replaces the
profile's existing IPv4 addresses and can interrupt connectivity.** The profile
is reactivated only if its settings or the active interface differ. An active
different profile on `eth0` is not replaced. After checking that the SGW route
is directly on `eth0`, the TBM replaces the neighbor entry for
`192.168.4.112` with `ec:fa:03:00:cb:11`. NetworkManager settings persist
across reboots; the neighbor entry is reapplied on each TBM startup. If setup
fails after changing the profile, the change is not automatically rolled back.
This setup requires `sudo`, `nmcli`, and `ip`.

Use `--skip-network-setup` to leave the network unchanged, including on a
different lab setup. On non-Raspberry Pi systems the automatic setup is
skipped. Custom `--local-ip` and `--sgw-ip` values are applied to automatic setup
on the Pi; use `--skip-network-setup` when the network is already managed.
`--interface` selects the capture interface and does not change the
automatic setup's `eth0` target.

For the configuration above, start the responder with the Pi's local address:

```sh
sudo .venv/bin/python run.py --sgw-responder \
  --local-ip 192.168.4.35
```

These addresses are also the defaults, so ordinary `run.py` startup needs no
address overrides. The file-transfer connection matches the SGW configuration:

```text
SGW 192.168.4.112:5001 -> TBM 192.168.4.35:5000 (TCP)
```

Port `5001` is bound by the SGW client. TBM listens on port `5000` and replies
on the accepted TCP connection to the SGW's source port. TBM does not need a
second listener on `5001`; it accepts connections from the configured SGW IP
without restricting its source port. The previous `10.187.104.92` lab endpoint
is still usable through an explicit `--endpoint-ip` override,
provided that address is assigned to the Pi and the SGW can route to it.

For manual setup, use `--skip-network-setup` and follow these steps:

1. Check the Pi's addresses, SGW route, and existing neighbor entry:

	```sh
	ip -br addr show dev eth0
	ip route get 192.168.4.112
	ip neigh show 192.168.4.112 dev eth0
	```

2. Confirm the Pi address is unused by other devices. If it is not
	already assigned to the Pi, add it temporarily. Use the correct prefix for
	your lab in place of `/24` if needed:

	```sh
	sudo ip addr add 192.168.4.35/24 dev eth0
	```

	Run the command only if the address is missing. The SGW must connect
	directly to `192.168.4.35:5000` as its file-transfer target.

3. If a static ARP entry is needed and no entry already exists, first confirm
	the SGW is directly reachable on `eth0` and its MAC is correct, then add it:

	```sh
	sudo ip neigh add 192.168.4.112 lladdr ec:fa:03:00:cb:11 nud permanent dev eth0
	ip neigh show 192.168.4.112 dev eth0
	```

	This only maps the SGW IP to its MAC on the Pi; it does not assign an IP
	to the SGW. If an entry already exists, inspect it rather
	than overwriting it. The Pi addresses and neighbor entry are temporary and
	may need to be restored after reboot or network reconfiguration.

4. Stop any previous responder using the same addresses and ports, then start
	the integrated responder:

	```sh
	sudo .venv/bin/python run.py --skip-network-setup --sgw-responder
	```

	Check for `TCP file receiver ready`. If a port is
	already in use, inspect its owner with `sudo ss -ltnup` before stopping it.

The default addresses and ports are:

| Traffic | Direction | Source | Destination |
| --- | --- | --- | --- |
| Manifest file transfer | SGW to Pi | `192.168.4.112:5001` TCP | `192.168.4.35:5000` TCP |
| Package JSON, VSP, DP, signature | Pi to SGW | `192.168.4.35`, ephemeral TCP port | `192.168.4.112:5001` TCP |
| Framed installation/ERC report | SGW to Pi | SGW-selected TCP port | `192.168.4.35:5000` TCP |
| Mapping observation, optional | SGW to Pi | SGW-selected TCP port | `192.168.4.35:2100` TCP |
| DoIP check, optional | Pi to SGW | Pi-selected TCP/UDP port | `192.168.4.112:13400` TCP/UDP |
| Legacy firmware upload | Pi to SGW | Pi-selected TCP port | `192.168.4.112:8001` TCP |

The TBM listens directly on `192.168.4.35:5000`; Linux performs the TCP handshake.
No DNS server or port-53 listener is started, and TBM does not stop or restart
system DNS services. The removed `--hostname`, `--answer-ip`, `--record`,
`--dns-ttl`, and `--sample-dns-flags` options are no longer accepted by either
launcher. Configure SGW to use the TBM IP directly.
Use `--tls-port 443` if the SGW expects port 443.
Without a certificate, the responder waits for a raw file from the configured
SGW IP. Send one file per TCP connection and close the sending side after the
last byte; the TBM saves files in `TBM_SW/Manifests` beside this version folder,
as `hw-manifest.bin` and `sw-manifest.bin`. After each complete transfer, the
corresponding existing file is atomically overwritten and the new file is
decoded. Empty or interrupted transfers and failed replacements leave the
previous file intact and never decode it as a new transfer. Completed files
that fail decoding remain available until replaced by a retry.
Server firmware downloads remain in `DOWNLOAD_DIR` (normally
`/home/admin/Downloads`). Empty connections
do not create a file. An interrupted receive is discarded when the TBM stops or
the socket reports an error. A clean TCP close marks the end of the file, but
cannot prove that all intended bytes were sent: there is no length, checksum, or
application-level acknowledgement in this protocol. The sender must not wait
for an acknowledgement before closing its sending side.

The receiver is always enabled. `--sgw-responder` (also spelled `--sgw-network`)
additionally starts a separate `tcpdump` capture in `../Logs` with a timestamped
filename; `--capture` requests this capture at an explicit path. This extra
capture requires `tcpdump`. Without either option, the TBM monitor still keeps
its own platform-specific capture and log.
Stopping the TBM stops the responder and both captures.
Use `--local-ip`, `--endpoint-ip`, and `--sgw-ip` for lab overrides;
they no longer require a separate responder flag. A listener
address must be assigned to the Pi before starting; a missing address, port
conflict, or insufficient permission causes startup to fail.

`--local-ip` sets the local source address and, unless `--endpoint-ip` overrides
it, the TCP receiver address. Optional responder settings include
`--interface`, `--capture`, `--tls-port`, `--sgw-transfer-port`, `--listen-mapping`, and
`--probe`. Port probes actively connect to SGW ports 13400, 2100 and 443 and
are disabled unless requested. The mapping listener observes incoming data on
port 2100 but does not implement or reply using the ECU-mapping protocol.
`--interface` selects the dedicated SGW capture interface; set the existing
`CAPTURE_INTERFACE` environment variable separately for the TBM monitor capture.

To accept TLS, provide `--cert` and `--key` for a server certificate trusted by
the SGW. `--client-ca` additionally requires and verifies a client certificate.
With certificates, the TBM receives the same raw manifest bytes over TLS,
one file per TLS connection; it is not an HTTP/FMA upload API. The standalone
diagnostic retains its HTTP observation behavior. Do not combine certificate
options with `--tcp-only`.

After a manual setup, stop the TBM and remove only the temporary entries you
added for this test. These commands do not undo persistent NetworkManager
settings:

```sh
sudo ip neigh del 192.168.4.112 dev eth0
sudo ip addr del 192.168.4.35/24 dev eth0
```

## Standalone SGW Diagnostic

The SGW diagnostic is independent of the TBM and uses only the Python standard
library plus the system `tcpdump` program. It does not provide a DNS service.

Run the diagnostic separately on an isolated, authorized test network:

```sh
sudo .venv/bin/python sgw_network_test.py \
	--tcp-only --tls-port 5000 \
	--capture sgw-network-test.pcap
```

The diagnostic requires `tcpdump`, an available TCP listener port, and the configured Pi
Ethernet address. It saves its own packet capture. The TBM monitor separately
captures and logs traffic; stopping either process does not stop the other. Do
not start both responders on the same addresses and ports at the same time.

Use `--cert` and `--key` with a server certificate trusted by the SGW to enable
the optional port 443 TLS listener. SGW must connect directly to the configured
listener IP and port. The SGW network service is a test responder, not an FMA API.
DoIP routing activation and ECU mapping are not implemented. The Ethernet TBM's
existing firmware upload still requires a compatible receiver at port 8001.

To observe the TCP handshake using an alternative lab address, first ensure
`10.187.104.92` is not used by another device and that the network is isolated.
Temporarily assign it to the Pi, then start the TCP-only listener:

```sh
sudo ip addr add 10.187.104.92/32 dev eth0
sudo .venv/bin/python sgw_network_test.py \
	--tcp-only --endpoint-ip 10.187.104.92 --capture sgw-tcp-test.pcap
```

The SGW SYN should now receive a kernel-generated SYN-ACK from the Pi; after
the SGW's final ACK, the listener logs that the TCP 3-way handshake completed.
It may report a TLS ClientHello, but then closes without completing TLS or
responding to HTTP. After the test, remove the address only if it was added for
this test:

```sh
sudo ip addr del 10.187.104.92/32 dev eth0
```

To check the SGW's DoIP TCP port and request its vehicle identification on an
authorized test network, run:

```sh
sudo .venv/bin/python run.py --mode doip-check --doip-ip 192.168.4.112
```

This only checks TCP connectivity and performs a UDP identification request;
it does not activate routing, send UDS commands, or transfer firmware. A lack of
identification response does not by itself prove the TCP DoIP service is absent.

## Tests

Install both dependency files to run the combined tests, then run
`.venv/bin/python -m unittest test_sgw_network_test -v`.