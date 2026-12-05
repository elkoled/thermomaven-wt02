#!/usr/bin/env python3
"""
ThermoMaven WT02 – local Bluetooth reader (no cloud, no official app).

Protocol (reverse-engineered from the ThermoMaven 1.9.30 Android app):
  * BLE service 0xFFFF, write char 0xFF01, notify char 0xFF02 (Espressif BluFi transport)
  * Messages are sent as BluFi "custom data" frames (type 0x4D), unencrypted, no checksum,
    split into fragments (frame-control bit 0x10, first 2 payload bytes = remaining length).
  * Each message = AA AA | compLen(u16 LE) | rawLen(u16 LE) | zstd(json) | crc16(hdr+comp) | crc16(json)
    with CRC-16/XMODEM.
  * The JSON envelope has cmdType, cmdData, ... After a "BT:apply:trust" handshake the base station
    pushes a "WT02:status:report" every ~10 s containing every probe.
  * Temperatures are integers in tenths of a degree Fahrenheit (1600 -> 160.0 °F).

Usage:
  python wt02.py                 # live view in °C
  python wt02.py --unit F        # live view in °F
  python wt02.py --csv log.csv   # also append every reading to a CSV file
  python wt02.py --raw           # print every decoded JSON message
"""
import argparse
import asyncio
import csv
import json
import os
import sys
import time
import uuid
try:
    from compression import zstd  # Python 3.14+ stdlib
except ImportError:  # older Python: pip install zstandard
    import zstandard as _zs

    class zstd:  # noqa: N801 - minimal shim with the same API
        compress = staticmethod(lambda b: _zs.ZstdCompressor().compress(b))
        decompress = staticmethod(lambda b: _zs.ZstdDecompressor().decompress(b, max_output_size=1 << 20))

from bleak import BleakClient, BleakScanner

WRITE_CHAR = "0000ff01-0000-1000-8000-00805f9b34fb"
NOTIFY_CHAR = "0000ff02-0000-1000-8000-00805f9b34fb"
BLUFI_CUSTOM_DATA = 0x4D  # (subtype 0x13 << 2) | data-frame
FC_FRAG = 0x10
MAGIC = b"\xaa\xaa"
DEFAULT_USER_ID = "0"


# ---------------------------------------------------------------- packet layer
def crc16_xmodem(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def pack(json_bytes: bytes) -> bytes:
    comp = zstd.compress(json_bytes)
    body = len(comp).to_bytes(2, "little") + len(json_bytes).to_bytes(2, "little") + comp
    return (MAGIC + body + crc16_xmodem(body).to_bytes(2, "little")
            + crc16_xmodem(json_bytes).to_bytes(2, "little"))


def unpack(packet: bytes) -> bytes:
    if packet[:2] != MAGIC:
        raise ValueError("bad magic")
    comp_len = int.from_bytes(packet[2:4], "little")
    raw_len = int.from_bytes(packet[4:6], "little")
    body = packet[2:6 + comp_len]
    crc_hdr = int.from_bytes(packet[6 + comp_len:8 + comp_len], "little")
    if crc16_xmodem(body) != crc_hdr:
        raise ValueError("crc mismatch")
    raw = zstd.decompress(packet[6:6 + comp_len])
    if len(raw) != raw_len:
        raise ValueError("length mismatch")
    return raw


# ---------------------------------------------------------------- device client
class WT02:
    def __init__(self, on_message, verbose=False):
        self.on_message = on_message
        self.verbose = verbose
        self.client = None
        self.seq = -1
        self.cmd_seq = int(time.time()) % 100000
        self.rx = bytearray()
        self.user_id = None
        self._got_user = asyncio.Event()

    async def find(self, timeout=20.0):
        return await BleakScanner.find_device_by_filter(
            lambda d, adv: (adv.local_name or d.name or "").startswith("TM-WT02"), timeout=timeout)

    def _on_notify(self, _char, data: bytearray):
        if len(data) < 4:
            return
        fc, length = data[1], data[3]
        payload = bytes(data[4:4 + length])
        if fc & FC_FRAG:
            self.rx += payload[2:]  # first two bytes = total remaining length
            return
        self.rx += payload
        packet, self.rx = bytes(self.rx), bytearray()
        try:
            msg = json.loads(unpack(packet))
        except Exception as e:  # noqa: BLE001
            if self.verbose:
                print(f"[undecodable frame: {e}] {packet.hex()}", file=sys.stderr)
            return
        if msg.get("userId") and self.user_id is None:
            self.user_id = msg["userId"]
            self._got_user.set()
        self.on_message(msg)

    async def _write_custom(self, data: bytes):
        mtu = max(23, self.client.mtu_size)
        chunk = mtu - 3 - 4 - 2
        i = 0
        while i < len(data):
            part = data[i:i + chunk]
            remaining = len(data) - i
            i += len(part)
            more = i < len(data)
            self.seq = (self.seq + 1) & 0xFF
            if more:
                payload, fc = remaining.to_bytes(2, "little") + part, FC_FRAG
            else:
                payload, fc = part, 0
            frame = bytes([BLUFI_CUSTOM_DATA, fc, self.seq, len(payload)]) + payload
            await self.client.write_gatt_char(WRITE_CHAR, frame, response=True)

    async def send(self, cmd_type, cmd_data=None):
        now = int(time.time() * 1000)
        self.cmd_seq += 1
        msg = {
            "cmdId": uuid.uuid4().hex, "cmdSeqNo": self.cmd_seq, "cmdType": cmd_type,
            "serverTime": now, "serverTimeSecond": now // 1000,
            "deviceId": "", "deviceType": "WT02",
            "cmdData": cmd_data if cmd_data is not None else {}, "protocol": "BT",
        }
        await self._write_custom(pack(json.dumps(msg, separators=(",", ":")).encode()))

    async def run(self, unit="C"):
        dev = await self.find()
        if dev is None:
            raise RuntimeError("No TM-WT02 found. Is the base station on and in range?")
        print(f"Connecting to {dev.name} ({dev.address}) ...")
        disconnected = asyncio.Event()
        async with BleakClient(dev, disconnected_callback=lambda _c: disconnected.set()) as client:
            self.client = client
            await client.start_notify(NOTIFY_CHAR, self._on_notify)
            # Harmless request; the receipt tells us which userId the base is bound to, so the
            # trust handshake reuses it and does NOT change the existing binding.
            await self.send("BT:Probe:Request")
            try:
                await asyncio.wait_for(self._got_user.wait(), 5)
            except asyncio.TimeoutError:
                pass
            await self.send("BT:apply:trust", {
                "userId": self.user_id or DEFAULT_USER_ID, "deviceModel": "python-wt02",
                "mode": "direct", "lengthUnit": "cm", "temperatureUnit": unit, "weightUnit": "g",
            })
            print("Connected. Waiting for status reports (every ~10 s). Ctrl+C to quit.\n")
            await disconnected.wait()
            print("Disconnected.")


# ---------------------------------------------------------------- presentation
def temp(v, unit):
    if v is None:
        return None
    f = v / 10.0
    return round(f if unit == "F" else (f - 32) / 1.8, 1)


def fmt(v, unit):
    return "  --  " if v is None else f"{v:6.1f}°{unit}"


def flatten_probe(p, unit):
    return {
        "probe": p.get("probeColor"),
        "serial": p.get("deviceSn"),
        "state": p.get("cookingState"),
        "internal": temp(p.get("curTemperature"), unit),
        "ambient": temp(p.get("curAmbientTemperature"), unit),
        "sensors": [temp(x, unit) for x in (p.get("areaTemperature") or [])],
        "target": temp((p.get("setParams") or [{}])[0].get("setTemperature"), unit),
        "battery": p.get("batteryValue"),
        "cook_sec": p.get("curCookSec"),
    }


def main():
    ap = argparse.ArgumentParser(description="Read ThermoMaven WT02 probes over Bluetooth")
    ap.add_argument("--unit", choices=["C", "F"], default="C")
    ap.add_argument("--csv", help="append readings to this CSV file")
    ap.add_argument("--raw", action="store_true", help="print every decoded JSON message")
    ap.add_argument("--reconnect", action="store_true", help="reconnect automatically on drop")
    args = ap.parse_args()

    writer = None
    if args.csv:
        new = not os.path.exists(args.csv)
        fh = open(args.csv, "a", newline="")
        writer = csv.writer(fh)
        if new:
            writer.writerow(["time", "probe", "serial", "state", f"internal_{args.unit}",
                             f"ambient_{args.unit}", f"target_{args.unit}", "battery",
                             f"sensors_{args.unit}"])

    def on_message(msg):
        if args.raw:
            print(json.dumps(msg, indent=1))
        if not str(msg.get("cmdType", "")).endswith(":status:report"):
            return
        d = msg.get("cmdData") or {}
        ts = time.strftime("%H:%M:%S")
        print(f"[{ts}] base: {d.get('globalStatus')}  battery {d.get('batteryValue')}%  "
              f"link {d.get('connectStatus')}")
        for p in d.get("probes") or []:
            r = flatten_probe(p, args.unit)
            sensors = " ".join(fmt(s, args.unit).strip() for s in r["sensors"]) or "-"
            print(f"   {r['probe']:<7} {r['state'] or '':<10} internal {fmt(r['internal'], args.unit)}"
                  f"  ambient {fmt(r['ambient'], args.unit)}  target {fmt(r['target'], args.unit)}"
                  f"  batt {r['battery'] if r['battery'] is not None else '--'}"
                  f"  sensors [{sensors}]")
            if writer:
                writer.writerow([ts, r["probe"], r["serial"], r["state"], r["internal"],
                                 r["ambient"], r["target"], r["battery"],
                                 ";".join("" if s is None else str(s) for s in r["sensors"])])
                fh.flush()

    async def loop():
        while True:
            try:
                await WT02(on_message, verbose=args.raw).run(args.unit)
            except Exception as e:  # noqa: BLE001
                print(f"Error: {e}", file=sys.stderr)
            if not args.reconnect:
                return
            await asyncio.sleep(3)

    try:
        asyncio.run(loop())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
