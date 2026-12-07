"""
serialdeck_d13.py -- dependency-free Python driver for the "D13" USB-CDC
secondary display (Hailian Zhixin / HLZX USB serial screen).

Verified on this machine (vendor app 2.1.5.54)
----------------------------------------------
* Hardware path: USB\VID_33C3&PID_F101&MI_00 (CDC-ACM, usbser.sys) -> COMx.
  The panel is NOT an HDMI monitor and NOT a libusb device; it is a virtual
  serial port.  (The vendor also ships an unrelated libusb MSDisplay SDK for
  a different product family -- this panel does not use it.)
* The vendor app's stack trace names the data path:
      D13DeviceClient.SendMjpegFrameAsync
        -> D13DeviceClient.WriteFrameChunk(SerialPort, chunk)
* Captured at the Win32 layer (every WriteFile on the COM handle):

    * one frame == one single WriteFile carrying one COMPLETE JPEG
    * baseline JPEG, SOF0, 440x1920, 3 components, 8-bit, standard DHTs
    * SOI FF D8 ... EOI FF D9, no header/length/checksum/escaping
    * ~108 KB per frame, ~25 frames per second sustained

  i.e. the entire rendering protocol is "JPEG-encode a 440x1920 frame and
  write it to the port".  There are no commands, no handshake on the wire and
  the panel sends nothing back.

* The vendor app renders a 1920x440 composition and rotates the payload
  before encoding
  (models.D13SerialNumberInfo.GetCompositionFrameSizeForPayloadRotation), so
  the pixels leaving the app are already 440x1920.

Usage
-----
    python serialdeck_d13.py --probe
    python serialdeck_d13.py --image picture.png
    python serialdeck_d13.py --demo --seconds 30
    python serialdeck_d13.py --video clip.mp4
    python serialdeck_d13.py --clock                # standalone info panel

Only one process can own the port: quit the vendor app (or switch its
streaming off) before driving the panel from Python.
"""
from __future__ import annotations

import argparse
import io
import math
import sys
import time
from dataclasses import dataclass

try:
    import serial
    from serial.tools import list_ports
except ImportError:  # pragma: no cover
    sys.exit("pyserial is required:  pip install pyserial")

try:
    from PIL import Image, ImageDraw
except ImportError:  # pragma: no cover
    sys.exit("Pillow is required:  pip install pillow")

VID = 0x33C3
PID = 0xF101

#: exact geometry the panel expects (read out of the vendor app's SOF0 marker)
PANEL_W, PANEL_H = 440, 1920

DEFAULT_BAUD = 921600
JPEG_QUALITY = 80


@dataclass
class PortInfo:
    device: str
    description: str
    hwid: str

    def __str__(self) -> str:
        return f"{self.device}: {self.description} [{self.hwid}]"


def find_ports() -> list[PortInfo]:
    """Candidate D13 serial panels, best match first."""
    scored: list[tuple[int, PortInfo]] = []
    for p in list_ports.comports():
        hwid = (p.hwid or "").upper()
        score = 0
        if p.vid == VID and p.pid == PID:
            score += 100
        elif f"VID_{VID:04X}" in hwid and f"PID_{PID:04X}" in hwid:
            score += 100
        elif f"VID_{VID:04X}" in hwid:
            score += 40
        if score:
            scored.append((score, PortInfo(p.device, p.description or "", p.hwid or "")))
    scored.sort(key=lambda t: -t[0])
    return [s[1] for s in scored]


# --------------------------------------------------------------- rendering
def fit(image: Image.Image, size: tuple[int, int] = (PANEL_W, PANEL_H),
        rotate: int | None = None) -> Image.Image:
    """Scale/crop any picture to exactly `size`.

    `rotate` is applied *before* fitting (degrees, clockwise, Pillow -90..270).
    When omitted, a portrait panel gets portrait sources as-is and landscape
    sources are turned 90 deg so they read along the strip.
    """
    img = image.convert("RGB")
    if rotate is None:
        rotate = 0 if img.height >= img.width else -90
    if rotate:
        img = img.rotate(rotate, expand=True)

    tw, th = size
    scale = max(tw / img.width, th / img.height)
    img = img.resize((max(1, round(img.width * scale)),
                      max(1, round(img.height * scale))), Image.LANCZOS)
    left = (img.width - tw) // 2
    top = (img.height - th) // 2
    return img.crop((left, top, left + tw, top + th))


def encode(image: Image.Image, quality: int = JPEG_QUALITY) -> bytes:
    """Encode one frame exactly the way the panel expects it."""
    buf = io.BytesIO()
    image.convert("RGB").save(
        buf, format="JPEG", quality=quality,
        subsampling=2,          # 4:2:0, matching the vendor app's DQT/SOF layout
        optimize=False, progressive=False,
    )
    return buf.getvalue()


# ------------------------------------------------------------------ device
class D13Display:
    """Writer for the D13 serial secondary panel."""

    def __init__(self, port: str, baud: int = DEFAULT_BAUD, timeout: float = 2.0):
        self.port = port
        self.baud = baud
        self.ser = serial.Serial(
            port=port, baudrate=baud,
            bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=timeout, write_timeout=timeout,
            rtscts=False, dsrdtr=False,
        )
        self.sent = 0
        self.bytes_sent = 0
        self.last_ms = 0.0

    def close(self) -> None:
        try:
            self.ser.close()
        except Exception:
            pass

    def __enter__(self) -> "D13Display":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def send_jpeg(self, jpeg: bytes) -> float:
        """Push one complete frame; returns elapsed milliseconds."""
        if jpeg[:2] != b"\xff\xd8" or jpeg[-2:] != b"\xff\xd9":
            raise ValueError("payload must be one complete JPEG (SOI...EOI)")
        t0 = time.perf_counter()
        self.ser.write(jpeg)          # one write == one WriteFile, as the vendor app does
        self.ser.flush()
        dt = (time.perf_counter() - t0) * 1000.0
        self.sent += 1
        self.bytes_sent += len(jpeg)
        self.last_ms = dt
        return dt

    def show(self, image: Image.Image, quality: int = JPEG_QUALITY,
             rotate: int | None = None) -> float:
        return self.send_jpeg(encode(fit(image, rotate=rotate), quality))

    def show_file(self, path: str, quality: int = JPEG_QUALITY,
                  rotate: int | None = None) -> float:
        with Image.open(path) as im:
            return self.show(im, quality, rotate)


# ------------------------------------------------------------------- modes
def mode_image(disp: D13Display, path: str, quality: int, rotate: int | None,
               hold: float) -> None:
    ms = disp.show_file(path, quality, rotate)
    print(f"sent {path} in {ms:.0f} ms ({disp.bytes_sent/1024:.0f} KB)")
    if hold:
        time.sleep(hold)


def mode_demo(disp: D13Display, seconds: float, fps: float, quality: int) -> None:
    frame_dt = 1.0 / fps
    t0 = time.time()
    n = 0
    try:
        while time.time() - t0 < seconds:
            t = time.time() - t0
            img = Image.new("RGB", (PANEL_W, PANEL_H), (8, 10, 24))
            d = ImageDraw.Draw(img)
            # vertical moving bar + text, sized for the 440x1920 strip
            y = int((PANEL_H - 640) * (0.5 + 0.5 * math.sin(t * 1.2)))
            d.rectangle([40, y, PANEL_W - 40, y + 320], fill=(0, 200, 255))
            d.rectangle([0, 0, PANEL_W - 1, PANEL_H - 1], outline=(255, 90, 0), width=6)
            d.text((24, 24), "PYTHON -> SERIALDECK", fill=(255, 255, 255))
            d.text((24, 48), f"frame {n}", fill=(180, 220, 255))
            d.text((24, 72), f"t = {t:6.1f}s", fill=(180, 220, 255))
            d.text((24, 96), f"{disp.last_ms:4.0f} ms/frame", fill=(255, 220, 0))
            dt = disp.send_jpeg(encode(img, quality)) / 1000.0
            n += 1
            time.sleep(max(0.0, frame_dt - dt))
    except KeyboardInterrupt:
        pass
    fps_actual = n / max(1e-6, time.time() - t0)
    print(f"sent {n} frames, {fps_actual:.1f} fps avg, "
          f"{disp.bytes_sent/1e6:.1f} MB total")


def mode_clock(disp: D13Display, quality: int) -> None:
    """Standalone info panel - no vendor app running."""
    try:
        while True:
            img = Image.new("RGB", (PANEL_W, PANEL_H), (6, 8, 18))
            d = ImageDraw.Draw(img)
            d.rectangle([0, 0, PANEL_W - 1, PANEL_H - 1], outline=(0, 200, 255), width=6)
            d.text((24, 24), "SERIALDECK", fill=(0, 220, 255))
            d.text((24, 60), time.strftime("%H:%M:%S"), fill=(255, 255, 255))
            d.text((24, 90), time.strftime("%Y-%m-%d"), fill=(160, 200, 255))
            for i in range(12):
                d.line([24, 240 + i * 130, PANEL_W - 24, 240 + i * 130], fill=(20, 40, 70))
            disp.send_jpeg(encode(img, quality))
            time.sleep(0.9)
    except KeyboardInterrupt:
        pass


def mode_video(disp: D13Display, path: str, quality: int) -> None:
    try:
        import cv2
    except ImportError:
        sys.exit("opencv-python is required for --video:  pip install opencv-python")
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        sys.exit(f"cannot open {path}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    n = 0
    t0 = time.time()
    try:
        while True:
            ok, bgr = cap.read()
            if not ok:
                break
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            disp.show(Image.fromarray(rgb), quality)
            n += 1
            time.sleep(max(0.0, 1.0 / fps - 0.004))
    except KeyboardInterrupt:
        pass
    finally:
        cap.release()
    print(f"streamed {n} frames in {time.time()-t0:.1f}s")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Drive the D13 USB-CDC secondary display from Python")
    ap.add_argument("--port", help="e.g. COM3 (auto-detected if omitted)")
    ap.add_argument("--baud", type=int, default=DEFAULT_BAUD,
                    help="ignored by the CDC panel; kept for completeness")
    ap.add_argument("--probe", action="store_true", help="list candidate ports and exit")
    ap.add_argument("--image", help="send one image file")
    ap.add_argument("--video", help="stream a video file")
    ap.add_argument("--demo", action="store_true", help="animated test pattern")
    ap.add_argument("--clock", action="store_true", help="standalone clock panel")
    ap.add_argument("--quality", type=int, default=JPEG_QUALITY, help="JPEG quality 1-95")
    ap.add_argument("--rotate", type=int, choices=[0, 90, 180, 270],
                    help="rotate source before fitting (default: auto)")
    ap.add_argument("--seconds", type=float, default=20.0, help="demo duration")
    ap.add_argument("--fps", type=float, default=15.0, help="demo frame rate")
    ap.add_argument("--hold", type=float, default=0.0, help="seconds to keep port open")
    args = ap.parse_args(argv)

    ports = find_ports()
    if args.probe or not (args.image or args.video or args.demo or args.clock):
        print("candidate D13 serial ports:")
        for p in ports:
            print("  ", p)
        if not ports:
            print("   (none found -- is the panel plugged in?)")
        return 0

    port = args.port or (ports[0].device if ports else None)
    if not port:
        print("no port given and none auto-detected", file=sys.stderr)
        return 2

    try:
        disp = D13Display(port, args.baud)
    except serial.SerialException as e:
        print(f"cannot open {port}: {e}\n"
              f"(only one process may own the port - is the vendor app "
              f"running and streaming to it?)", file=sys.stderr)
        return 3

    with disp:
        if args.image:
            mode_image(disp, args.image, args.quality, args.rotate, args.hold)
        if args.video:
            mode_video(disp, args.video, args.quality)
        if args.demo:
            mode_demo(disp, args.seconds, args.fps, args.quality)
        if args.clock:
            mode_clock(disp, args.quality)
        print(f"total {disp.sent} frames / {disp.bytes_sent/1e6:.2f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
