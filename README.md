# thermomaven-wt02

Read your **ThermoMaven WT02** wireless meat thermometer from Python over Bluetooth Low Energy. It runs fully locally, with no cloud account and no official app.

ThermoMaven discontinued the app version that supports the WT02, and the old APK no longer installs on current Android versions. This project keeps the hardware usable instead of letting it become e-waste.

## Features

- Finds and connects to the base station (`TM-WT02-xxxx`) automatically
- Live readout of every probe: core temperature, ambient temperature, temperatures along the probe, target, battery and cooking state
- °C or °F
- Optional CSV logging and automatic reconnect
- Works on macOS, Linux and Windows (anything [bleak](https://github.com/hbldh/bleak) supports)

## Install

```bash
git clone https://github.com/elkoled/thermomaven-wt02.git
cd thermomaven-wt02
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

You need Python 3.10+. On Python 3.14+, zstd support is built in. On older versions, `zstandard` is installed from `requirements.txt`.

## Usage

```bash
.venv/bin/python wt02.py                               # live view in °C
.venv/bin/python wt02.py --unit F                      # °F
.venv/bin/python wt02.py --csv cook.csv --reconnect    # log to CSV, reconnect on drop
.venv/bin/python wt02.py --raw                         # dump every decoded JSON message
```

Example output:

```
[01:08:12] base: online  battery 18%  link both
   probe1  charging   internal   --    ambient   --    target   71.1°C  batt --  sensors [-]
   probe2  charging   internal   --    ambient   --    target   76.7°C  batt --  sensors [-]
```

The base station doesn't report temperatures for docked (charging) probes. Take a probe out of the dock to get readings.

On macOS, allow Bluetooth access for your terminal the first time it asks.

## Protocol notes

Worked out from the ThermoMaven 1.9.30 Android app for interoperability.

| Layer | Details |
|---|---|
| GATT | Service `0xFFFF`, write `0xFF01`, notify `0xFF02` (Espressif BluFi transport) |
| Frames | BluFi custom-data frames: `type=0x4D`, `frameCtrl`, `seq`, `len`, `payload`. Unencrypted, no checksum. Fragment flag `0x10`; the first 2 payload bytes of a fragment are the remaining total length. |
| Packet | `AA AA` + `compLen u16le` + `rawLen u16le` + `zstd(json)` + `crc16(header+comp)` + `crc16(json)`. CRC-16/XMODEM. |
| Messages | JSON envelope: `cmdId`, `cmdSeqNo`, `cmdType`, `cmdData`, `deviceType: "WT02"`, `protocol: "BT"` |
| Handshake | Send `BT:apply:trust` (`mode: "direct"`). The base then pushes `WT02:status:report` every ~10 s. |
| Units | Temperatures are integers in tenths of °F (`1600` = 160.0 °F) |

Other commands defined by the app: `BT:Probe:Request`, `BT:Probe:List`, `BT:cooking:data`, `BT:WIFI:List`, `BT:Config:WIFI`, `device:setting:modify` and more.

The trust handshake reuses the user ID the base station is already bound to, read from the base's own messages. Your existing pairing and Wi‑Fi setup are not changed.

## Disclaimer

This is an unofficial project, not affiliated with or endorsed by ThermoMaven. Use at your own risk.

## License

MIT
