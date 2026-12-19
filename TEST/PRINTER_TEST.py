#!/usr/bin/env python3
"""
Stand-alone print test for the Insightzz coal-sampling printer board.
Python 3 stdlib only — runs as-is on Ubuntu (or Windows).

Frame layout (same as SCRIPTS/PRINTER.py, verified against Deep's frames):
    A5 5A | cmd(2) | 01 00 | len(4, big-endian) | CRC16(hdr+len) | CRC16(json) | json
    cmd 02 05 = group START/STOP      cmd 01 10 = update message fields
    CRC16 = CRC-16/X-25 (poly 0x1021 reflected, init 0xFFFF, xorout 0xFFFF)

Examples
    # just show the hex frames, send nothing
    python3 printer_test.py --dry-run --qr "https://example.com/report.pdf"

    # print a QR on the Vikram board (G4 / h1)
    python3 printer_test.py --ip 192.168.0.10 --qr "https://example.com/report.pdf"

    # stop the group afterwards
    python3 printer_test.py --ip 192.168.0.10 --stop

    # stop -> start -> data with all three h1 keys, then listen 10 s
    python3 printer_test.py --ip 192.168.0.10 --stop-first --delay 3 --listen 10 \\
        --qr "https://example.com/x.pdf" --eth1 "-" --eth2 20261212130000
"""
import argparse
import json
import socket
import sys
import time

HDR_GROUP = "A55A02050100"
HDR_DATA  = "A55A01100100"


def crc16_x25(data: bytes) -> bytes:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return (crc ^ 0xFFFF).to_bytes(2, "big")


def build_packet(header_hex: str, json_text: str) -> bytes:
    header = bytes.fromhex(header_hex)
    body   = json_text.encode("ascii")
    length = len(body).to_bytes(4, "big")
    return header + length + crc16_x25(header + length) + crc16_x25(body) + body


def decode_packet(hex_str: str) -> None:
    b = bytes.fromhex(hex_str.replace(" ", ""))
    hdr, ln, c1, c2, body = b[:6], b[6:10], b[10:12], b[12:14], b[14:]
    n = int.from_bytes(ln, "big")
    print(f"header  : {hdr.hex().upper()}")
    print(f"length  : {n}  (actual {len(body)}) {'OK' if n == len(body) else 'MISMATCH'}")
    print(f"crc hdr : {c1.hex().upper()}  {'OK' if c1 == crc16_x25(hdr + ln) else 'BAD'}")
    print(f"crc body: {c2.hex().upper()}  {'OK' if c2 == crc16_x25(body) else 'BAD'}")
    print(f"json    : {body.decode('ascii', 'replace')}")


def group_json(group: str, message: str, action: str) -> str:
    return json.dumps([{"GroupName": group, "SelectMessage": message,
                        "ResetMessage": True, "Action": action}], separators=(",", ":"))


def data_json(message: str, fields: dict) -> str:
    return json.dumps({"MessageName": message, "KeyValue": [fields]}, separators=(",", ":"))


def read_frames(sock, window: float):
    """Collect every complete A55A frame the board sends within `window` s."""
    buf, frames, end = b"", [], time.time() + window
    while time.time() < end:
        sock.settimeout(max(0.05, end - time.time()))
        try:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        except socket.timeout:
            break
        while True:
            i = buf.find(b"\xA5\x5A")
            if i < 0 or len(buf) - i < 14:
                break
            n = int.from_bytes(buf[i + 6:i + 10], "big")
            if len(buf) - i < 14 + n:
                break
            frames.append(buf[i:i + 14 + n])
            buf = buf[i + 14 + n:]
    if buf:
        frames.append(buf)          # leftover / non-framed bytes
    return frames


def show_reply(f: bytes):
    if f[:2] == b"\xA5\x5A" and len(f) >= 14:
        print(f"<- [{f[2:6].hex().upper()}] {f[14:].decode('ascii', 'replace')}")
    else:
        print(f"<- (raw) {f.hex().upper()}")


def send(ip: str, port: int, frames, delay: float, listen: float) -> None:
    with socket.create_connection((ip, port), timeout=10) as s:
        for i, (tag, pkt) in enumerate(frames):
            print(f"-> {tag}: {pkt[14:].decode('ascii')}")
            s.sendall(pkt)
            wait = delay if i < len(frames) - 1 else listen
            replies = read_frames(s, wait)
            if not replies:
                print("<- (no reply)")
            for f in replies:
                show_reply(f)


def main() -> int:
    ap = argparse.ArgumentParser(description="Printer board test tool")
    ap.add_argument("--ip", default="192.168.0.10")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--group", default="G4")
    ap.add_argument("--message", default="h1")
    ap.add_argument("--qr", help="value for Eth_0 (the QR content)")
    ap.add_argument("--eth1", help="optional Eth_1 value (only if h1 has it)")
    ap.add_argument("--eth2", help="optional Eth_2 value (only if h1 has it)")
    ap.add_argument("--delay", type=float, default=10.0, help="seconds between START and DATA")
    ap.add_argument("--stop", action="store_true", help="send STOP for the group")
    ap.add_argument("--stop-first", action="store_true", help="send STOP before START")
    ap.add_argument("--listen", type=float, default=8.0, help="seconds to read replies after last frame")
    ap.add_argument("--dry-run", action="store_true", help="print frames, do not send")
    ap.add_argument("--decode", metavar="HEX", help="decode/verify a captured frame and exit")
    a = ap.parse_args()

    if a.decode:
        decode_packet(a.decode)
        return 0

    frames = []
    if a.stop:
        frames.append(("STOP", build_packet(HDR_GROUP, group_json(a.group, a.message, "Stop"))))
    else:
        if not a.qr:
            ap.error("--qr is required unless --stop or --decode is used")
        fields = {"Eth_0": a.qr}
        if a.eth1 is not None:
            fields["Eth_1"] = a.eth1
        if a.eth2 is not None:
            fields["Eth_2"] = a.eth2
        if a.stop_first:
            frames.append(("STOP", build_packet(HDR_GROUP, group_json(a.group, a.message, "Stop"))))
        frames.append(("START", build_packet(HDR_GROUP, group_json(a.group, a.message, "Start"))))
        frames.append(("DATA", build_packet(HDR_DATA, data_json(a.message, fields))))

    if a.dry_run:
        for tag, pkt in frames:
            print(f"{tag}: {pkt.hex().upper()}")
        return 0

    send(a.ip, a.port, frames, a.delay, a.listen)
    return 0


if __name__ == "__main__":
    sys.exit(main())