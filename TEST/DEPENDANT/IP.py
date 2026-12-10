# import cv2
# import os
# import time
# import traceback

# import numpy as np

# from hikvisionapi import Client

# class IPCamera:

#     def __init__(self, config: dict):
#         self.config = config
#         self.client = None
#         self.channel = int(self.config.get("channel", 101))
#         self._is_connected = False


#     def initialize(self):
#         try:
#             ip = self.config.get("ip")
#             user = self.config.get("user")
#             password = self.config.get("password")
#             if not (ip and user and password): raise ValueError("IP, user and password must be provided in config")

#             self.client = Client(f"http://{ip}", user, password)

#             try:
#                 _ = self.client.Streaming.channels[self.channel].picture(method='get', type='opaque_data')
#                 self._is_connected = True
#                 return True
#             except Exception:
#                 # still consider client created, but mark not connected
#                 self._is_connected = False
#                 return False
            
#         except Exception as e:
#             print(f"IPCamera initialize error: {e}")
#             print(traceback.format_exc())
#             self.client = None
#             self._is_connected = False

#         return False
    
#     def capture(self, save=True, timeout=10):
#         if not self.client:
#             print("IPCamera: client not initialized")
#             return None

#         try:
#             vid = self.client.Streaming.channels[self.channel].picture(method='get', type='opaque_data')
#             bytes_buf = b''
#             img = None
#             for chunk in vid.iter_content(chunk_size=1024):
#                 bytes_buf += chunk
#                 a = bytes_buf.find(b'\xff\xd8')
#                 b = bytes_buf.find(b'\xff\xd9')
#                 if a != -1 and b != -1:
#                     jpg = bytes_buf[a:b+2]
#                     bytes_buf = bytes_buf[b+2:]
#                     img = cv2.imdecode(np.frombuffer(jpg, dtype=np.uint8), cv2.IMREAD_COLOR)
#                     break


#             if img is None:
#                 print("IPCamera: failed to decode image")
#                 return None

#             # Optionally save
#             if save:
#                 save_path = self.config.get("save_path")
#                 name = self.config.get("name", "ipcam")
#                 if save_path:
#                     os.makedirs(save_path, exist_ok=True)
#                     filename = os.path.join(save_path, f"{name}_{int(time.time()*1000)}.jpg")
#                     cv2.imwrite(filename, img)
#             return img

#         except Exception as e:
#             print(f"IPCamera capture error: {e}")
#             print(traceback.format_exc())
#             self._is_connected = False
#         return None
    
#     def deinitialize(self):
#         try:
#             self.client = None
#             self._is_connected = False
#             return True
#         except Exception as e:
#             print(f"IPCamera deinitialize error: {e}")
#             return False







"""
DEPENDANT/IP.py — IPCamera for CP Plus (Dahua-OEM) cameras, e.g. CP-UNC-TA81L3C-LQ.

Drop-in replacement for the old Hikvision (hikvisionapi / ISAPI) version.
Same public interface:  initialize() -> bool,  capture(save=True, timeout=10) -> img | None,
deinitialize() -> bool

Two capture modes (config["mode"]):

  "rtsp"      (default) One background reader per camera keeps the newest decoded frame
              from the RTSP stream. capture() returns a copy instantly, so the 1 s
              background loop and the 0.1 s sample loop can share one connection.
              Reconnects on its own if the camera drops.
              URL: rtsp://user:pass@ip:554/cam/realmonitor?channel=1&subtype=0

  "snapshot"  Each capture() is an HTTP GET to /cgi-bin/snapshot.cgi (digest auth).
              Simple, no video decoding, but an 8MP snapshot often takes 0.3–1 s,
              so it cannot keep up with the 0.1 s sample loop.

Optional config keys:
  channel        (1)        camera channel, 1-based on CP Plus / Dahua
  subtype        (0)        0 = main stream (full 8MP), 1 = sub stream (low res)
  rtsp_port      (554)
  http_port      (80)
  auth           ("digest") "digest" or "basic" for snapshot mode
  max_frame_age  (3.0)      seconds; capture() returns None if the newest frame is older
  save_path, name           same as before, used when capture(save=True)
"""

import os
import time
import threading
import traceback
from urllib.parse import quote

# Use TCP for RTSP (UDP drops packets on 8MP frames -> grey/smeared images).
# Must be set before the first cv2.VideoCapture is created.
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")

import cv2
import numpy as np
import requests
from requests.auth import HTTPBasicAuth, HTTPDigestAuth


class IPCamera:

    def __init__(self, config: dict):
        self.config = config
        self.ip = config.get("ip")
        self.user = config.get("user")
        self.password = config.get("password")
        self.name = config.get("name", "ipcam")

        self.mode = str(config.get("mode", "rtsp")).lower()
        self.channel = int(config.get("channel", 1))
        self.subtype = int(config.get("subtype", 0))
        self.rtsp_port = int(config.get("rtsp_port", 554))
        self.http_port = int(config.get("http_port", 80))
        self.auth_type = str(config.get("auth", "digest")).lower()
        self.max_frame_age = float(config.get("max_frame_age", 3.0))
        self.reconnect_delay = float(config.get("reconnect_delay", 2.0))

        # RTSP reader state
        self._lock = threading.Lock()
        self._frame = None
        self._frame_ts = 0.0
        self._stop = threading.Event()
        self._reader = None

        # Snapshot state
        self._session = None

        self._is_connected = False
        self.client = None  # kept for compatibility with old code that checks .client

    # ------------------------------------------------------------------ helpers

    @property
    def is_connected(self) -> bool:
        return self._is_connected

    def _rtsp_url(self) -> str:
        # '@' and other special characters in the password must be URL-encoded
        u = quote(self.user, safe="")
        p = quote(self.password, safe="")
        return (f"rtsp://{u}:{p}@{self.ip}:{self.rtsp_port}"
                f"/cam/realmonitor?channel={self.channel}&subtype={self.subtype}")

    def _snapshot_url(self) -> str:
        return f"http://{self.ip}:{self.http_port}/cgi-bin/snapshot.cgi?channel={self.channel}"

    def _open_rtsp(self):
        url = self._rtsp_url()
        try:
            # OpenCV >= 4.5.2 accepts open/read timeouts; without them a dead camera
            # can block read() for a long time.
            cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000,
                cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000,
            ])
        except (TypeError, AttributeError, cv2.error):
            cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass
        return cap

    # ------------------------------------------------------------- RTSP reader

    def _reader_loop(self):
        while not self._stop.is_set():
            cap = None
            try:
                cap = self._open_rtsp()
                if cap is None or not cap.isOpened():
                    self._is_connected = False
                    print(f"IPCamera {self.name}: RTSP open failed ({self.ip}), retrying")
                    self._stop.wait(self.reconnect_delay)
                    continue

                print(f"IPCamera {self.name}: RTSP connected ({self.ip})")
                fails = 0
                while not self._stop.is_set():
                    ok, frame = cap.read()
                    if ok and frame is not None:
                        with self._lock:
                            self._frame = frame
                            self._frame_ts = time.time()
                        self._is_connected = True
                        fails = 0
                    else:
                        fails += 1
                        if fails >= 25:
                            print(f"IPCamera {self.name}: RTSP read failing, reconnecting")
                            break
                        time.sleep(0.02)

            except Exception as e:
                print(f"IPCamera {self.name}: RTSP reader error: {e}")
                print(traceback.format_exc())
            finally:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
                self._is_connected = False

            self._stop.wait(self.reconnect_delay)

    def _start_reader(self):
        if self._reader is not None and self._reader.is_alive():
            return
        self._stop.clear()
        self._reader = threading.Thread(target=self._reader_loop,
                                        name=f"rtsp-{self.name}", daemon=True)
        self._reader.start()

    # ---------------------------------------------------------------- snapshot

    def _snapshot(self, timeout: float):
        r = self._session.get(self._snapshot_url(), timeout=timeout)
        if r.status_code != 200:
            raise RuntimeError(f"snapshot HTTP {r.status_code}")
        img = cv2.imdecode(np.frombuffer(r.content, dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise RuntimeError(f"snapshot not a JPEG ({r.headers.get('Content-Type')})")
        return img

    # -------------------------------------------------------------- public API

    def initialize(self, wait_first_frame: float = 10.0) -> bool:
        try:
            if not (self.ip and self.user and self.password):
                raise ValueError("IP, user and password must be provided in config")

            if self.mode == "snapshot":
                self._session = requests.Session()
                if self.auth_type == "basic":
                    self._session.auth = HTTPBasicAuth(self.user, self.password)
                else:
                    self._session.auth = HTTPDigestAuth(self.user, self.password)
                self.client = self._session
                try:
                    self._snapshot(timeout=10)
                    self._is_connected = True
                except Exception as e:
                    print(f"IPCamera {self.name}: snapshot test failed: {e}")
                    self._is_connected = False
                return self._is_connected

            # RTSP: start the reader (it keeps retrying in the background even if
            # the first connect fails) and wait briefly for a first frame.
            self.client = True
            self._start_reader()
            deadline = time.time() + wait_first_frame
            while time.time() < deadline:
                with self._lock:
                    if self._frame is not None:
                        return True
                time.sleep(0.1)
            return False

        except Exception as e:
            print(f"IPCamera initialize error: {e}")
            print(traceback.format_exc())
            self.client = None
            self._is_connected = False
        return False

    def capture(self, save=True, timeout=10):
        if not self.client:
            print("IPCamera: client not initialized")
            return None

        try:
            if self.mode == "snapshot":
                try:
                    img = self._snapshot(timeout=timeout)
                    self._is_connected = True
                except Exception as e:
                    print(f"IPCamera {self.name}: snapshot error: {e}")
                    self._is_connected = False
                    return None
            else:
                # If the reader thread died for any reason, bring it back
                if self._reader is None or not self._reader.is_alive():
                    self._start_reader()
                with self._lock:
                    frame, ts = self._frame, self._frame_ts
                if frame is None or (time.time() - ts) > self.max_frame_age:
                    return None  # no fresh frame (camera offline / reconnecting)
                img = frame.copy()

            if save:
                save_path = self.config.get("save_path")
                if save_path:
                    os.makedirs(save_path, exist_ok=True)
                    filename = os.path.join(save_path, f"{self.name}_{int(time.time() * 1000)}.jpg")
                    cv2.imwrite(filename, img)
            return img

        except Exception as e:
            print(f"IPCamera capture error: {e}")
            print(traceback.format_exc())
            self._is_connected = False
        return None

    def deinitialize(self):
        try:
            self._stop.set()
            if self._reader is not None:
                self._reader.join(timeout=7)
            self._reader = None
            if self._session is not None:
                self._session.close()
            self._session = None
            with self._lock:
                self._frame = None
            self.client = None
            self._is_connected = False
            return True
        except Exception as e:
            print(f"IPCamera deinitialize error: {e}")
            return False


# ---------------------------------------------------------------- quick test
# python3 IP.py 192.168.1.102 admin 'Insightzz@123'            (tests both modes)
if __name__ == "__main__":
    import sys

    if len(sys.argv) < 4:
        print("usage: python3 IP.py <ip> <user> <password> [rtsp|snapshot|both]")
        sys.exit(1)

    ip, user, pwd = sys.argv[1:4]
    which = sys.argv[4] if len(sys.argv) > 4 else "both"
    modes = ["rtsp", "snapshot"] if which == "both" else [which]

    for m in modes:
        cam = IPCamera({"ip": ip, "user": user, "password": pwd, "name": f"TEST_{m}", "mode": m})
        t0 = time.time()
        ok = cam.initialize()
        print(f"[{m}] initialize: {ok}  ({time.time() - t0:.2f}s)")
        if ok:
            times = []
            img = None
            for _ in range(5):
                t = time.time()
                img = cam.capture(save=False)
                times.append(time.time() - t)
                time.sleep(0.2)
            if img is not None:
                out = f"test_{m}_{ip.replace('.', '_')}.jpg"
                cv2.imwrite(out, img)
                print(f"[{m}] frame {img.shape[1]}x{img.shape[0]}, "
                      f"avg capture {sum(times) / len(times) * 1000:.0f} ms, saved {out}")
            else:
                print(f"[{m}] capture returned None")
        cam.deinitialize()