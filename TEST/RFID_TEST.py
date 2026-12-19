#!/usr/bin/env python3
"""Find the RFID reader's open TCP ports, connect to them, and print
whatever the reader sends (hex + text) when a tag is read.

Usage:  python3 rfid_watch.py [reader_ip]      (default 192.168.0.200)
Stop:   Ctrl+C
"""
import select
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor

IP = sys.argv[1] if len(sys.argv) > 1 else "192.168.0.200"


def is_open(port):
    s = socket.socket()
    s.settimeout(0.3)
    try:
        return port if s.connect_ex((IP, port)) == 0 else None
    finally:
        s.close()


print(f"Scanning all TCP ports on {IP} (about 1 minute)...")
with ThreadPoolExecutor(max_workers=400) as ex:
    open_ports = [p for p in ex.map(is_open, range(1, 65536)) if p]

if not open_ports:
    print("No open TCP ports. The reader is probably set to connect OUT to a server.")
    print("Set its server IP to this PC on its web page / config tool, then run:")
    print("  nc -l -k 6000 | xxd      (use the port you set)")
    sys.exit(1)

print("Open ports:", ", ".join(map(str, open_ports)))

socks = {}
for p in open_ports:
    try:
        s = socket.create_connection((IP, p), timeout=2)
        s.setblocking(False)
        socks[s] = p
    except OSError as e:
        print(f"  port {p}: could not connect ({e})")

print("\nConnected. Hold a tag in front of the reader. Ctrl+C to stop.\n")
try:
    while socks:
        ready, _, _ = select.select(list(socks), [], [], 1)
        for s in ready:
            port = socks[s]
            try:
                data = s.recv(4096)
            except OSError:
                data = b""
            if not data:
                print(f"[port {port}] closed by reader")
                del socks[s]
                s.close()
                continue
            hexstr = " ".join(f"{b:02X}" for b in data)
            text = "".join(chr(b) if 32 <= b < 127 else "." for b in data)
            print(f"{time.strftime('%H:%M:%S')}  port {port}  ({len(data)} bytes)")
            print(f"  HEX : {hexstr}")
            print(f"  TEXT: {text}")
    print("All connections closed by the reader.")
except KeyboardInterrupt:
    print("\nStopped.")