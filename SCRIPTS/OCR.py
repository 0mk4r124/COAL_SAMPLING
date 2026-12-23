"""
SCRIPTS/OCR.py - number plate reading service.

    CAM2 photo -> Mask R-CNN (VEHICLE_NUMBER_ROI box) -> crop -> PaddleOCR -> clean number

Runs as its own service tab ("Number Plate OCR") in SERVICE_MANAGER/MANAGE.py,
so everything it reads is visible there and in LOGS/OCR.log.
MAIN_MANAGER asks for a read on the first RFID tag, while the scan is running. If the vehicle is not in
the database, the number is filled into the operator's Add Vehicle popup; when
nothing is read the field stays empty and is typed by hand. MAIN_MANAGER never
waits for this service, so the cycle runs the same way if it is stopped.

ON / OFF switch: NUMBER_PLATE_OCR_ENABLED in MAIN_MANAGER.py. When it is False
no request arrives here, so the models are never loaded.

MQTT contract
    IN   manager/ocr   {"action": "read_plate", "uid", "image_path"}
                       {"action": "load_models"}   sent at start when OCR is on
                       {"action": "bypass"}        sent at start when OCR is off
    OUT  ocr/status    {"action": "plate_result", "uid", "number", "status",
                        "raw_text", "ocr_confidence", "detection_confidence", "crop_path"}

    number  "" when nothing could be read
    status  OK        reliable
            CHECK     text was seen but it is doubtful - look at the crop
            NO_TEXT   plate found, OCR saw nothing
            NO_PLATE  no VEHICLE_NUMBER_ROI in the photo
            NO_IMAGE  vehicle photo missing or unreadable
            ERROR     see the log

Output: NUMBER_PLATE/<uid>_<nn>_<number or UNREAD>.jpg (cropped plates only)

Test by hand, without MQTT or a truck:
    python OCR.py photo.jpg            one photo
    python OCR.py /path/to/folder      every photo in a folder
"""

import os
# torch and paddle each bring their own Intel OpenMP DLL. On Windows the second one
# stops the whole program ("OMP: Error #15") unless this is set before both load.
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

import re
import sys
import json
import time
import traceback
import importlib.util

import cv2
import numpy as np

from DEPENDANT.LOGGING import initializeLogger

# ═══════════════════════════════════════════════════════════════════════════════
# CONFIG
# ═══════════════════════════════════════════════════════════════════════════════

BASE_FILE_PATH = os.environ.get('BASE_FILE_PATH', 'C:/Users/COAL_SAMPLING_1/PRODUCTION_CODE/COAL_SAMPLING/')
LOGS_PATH      = os.path.join(BASE_FILE_PATH, "LOGS")
PLATE_IMG_PATH = os.path.join(BASE_FILE_PATH, "NUMBER_PLATE")

# Same model files LOGIC.py uses
MODEL_CONFIG_PATH = os.path.join(BASE_FILE_PATH, "MODEL", "configs", "COCO-InstanceSegmentation", "mask_rcnn_R_101_FPN_3x.yaml")
MODEL_PATH        = os.path.join(BASE_FILE_PATH, "MODEL", "coal_sampling_model_27aug")
MODEL_FILE        = "model_final.pth"
CLASS_JSON        = os.path.join(MODEL_PATH, "coal_sampling_27aug.json")

TARGET_CLASS         = "VEHICLE_NUMBER_ROI"
CONFIDENCE_THRESHOLD = 0.50     # plate box confidence from Mask R-CNN
PADDING_RATIO        = 0.05     # extra margin around the box so edge letters are not cut
# CAM_CAPTURE.py flips CAM2 left-right at Dhar, so the plate may arrive mirrored.
# "auto" -> read as it is; if that is not clear, read the mirrored picture too.
#           The way that worked is tried first on the next vehicle.
# True   -> always mirror  |  False -> never mirror   (faster, once you know which)
FLIP_PLATE           = "auto"
MIN_OCR_SCORE        = 0.80     # below this the result is marked CHECK

# False -> always CPU (Dhar: detectron2_cpu environment, plain paddlepaddle package).
# True  -> GPU for both plate detection and OCR, needs paddlepaddle-gpu. Without a
#          usable GPU it falls back to CPU and says so in the log.
USE_GPU = False
GPU_ID  = 0

# "medium" = highest PP-OCRv6 model, most accurate | "small" = balanced | "tiny" = fastest.
# If a read takes too long on the CPU, use "small".
# The first run downloads the chosen model once, so it needs internet.
OCR_MODEL_SIZE = "medium"

IMAGE_WAIT_TIMEOUT = 15         # s - CAM_CAPTURE may still be writing the vehicle photo

TOPIC_IN  = "manager/ocr"
TOPIC_OUT = "ocr/status"

logger = initializeLogger("OCR", LOGS_PATH=LOGS_PATH)


def _log(msg: str, level: str = "info"):
    print(f"[OCR] {msg}")
    if logger:
        getattr(logger, level, logger.info)(msg)


# ═══════════════════════════════════════════════════════════════════════════════
# STEP 1: CLEAN THE OCR TEXT
# ═══════════════════════════════════════════════════════════════════════════════

STATE_CODES = set(
    "AN AP AR AS BR CG CH DD DL DN GA GJ HP HR JH JK KA KL LA LD MH ML MN MP MZ "
    "NL OD OR PB PY RJ SK TG TN TR TS UA UK UP WB".split()
)
# OCR mixes up look-alikes. The position in the plate tells us which one is right.
TO_DIGIT = {"O": "0", "Q": "0", "D": "0", "I": "1", "L": "1", "Z": "2",
            "A": "4", "S": "5", "G": "6", "T": "7", "B": "8"}
TO_LETTER = {"0": "O", "1": "I", "2": "Z", "4": "A", "5": "S", "6": "G", "8": "B"}


def fit_to_pattern(text, pattern):
    """Force text into a pattern (A = letter, 9 = digit). Returns (text, changes) or None."""
    out, changes = "", 0
    for ch, kind in zip(text, pattern):
        right_type = ch.isdigit() if kind == "9" else ch.isalpha()
        if not right_type:
            ch = (TO_DIGIT if kind == "9" else TO_LETTER).get(ch)
            if ch is None:
                return None
            changes += 1
        out += ch
    return out, changes


def looks_like_missing_digit(before, number, pattern):
    """True when the number fits the pattern but the OCR may have dropped a digit."""
    if pattern.startswith("99"):
        return False
    # 'OD02AB123' would become 'OD02A8123': a letter was turned into the first of the 4 digits.
    first = len(pattern) - 4
    if before[first] != number[first]:
        return True
    # 'OD2AB1234': only Delhi (DL1...) normally has a one-digit district.
    one_digit_district = pattern[3:4] != "9" or len(pattern) == 7
    return one_digit_district and number[:2] != "DL"


def clean_plate_text(raw):
    """'CG04 M8 1234' -> ('CG04MB1234', 1, True). Returns (number, changes, sure)."""
    text = re.sub(r"[^A-Z0-9]", "", raw.upper())

    # State plates: OD 02 AB 1234.  Bharat series: 22 BH 1234 AB.
    patterns = ["AA" + "9" * d + "A" * s + "9999" for d in (2, 1) for s in (2, 1, 3, 0)]
    patterns += ["99AA9999AA", "99AA9999A"]

    best = None
    for order, pattern in enumerate(patterns):
        for start in range(len(text) - len(pattern) + 1):
            before = text[start:start + len(pattern)]
            fitted = fit_to_pattern(before, pattern)
            if fitted is None:
                continue
            number, changes = fitted
            if pattern.startswith("99"):
                valid = number[2:4] == "BH"
            else:
                valid = number[:2] in STATE_CODES
            if not valid:
                continue
            unused = len(text) - len(pattern)       # use as many characters as possible
            key = (unused, changes, order)
            if best is None or key < best[0]:
                sure = (changes <= 2 and unused == 0
                        and not looks_like_missing_digit(before, number, pattern))
                best = (key, number, changes, sure)
    return (best[1], best[2], best[3]) if best else ("", 0, False)


# ═══════════════════════════════════════════════════════════════════════════════
# STEP 2: OCR ON THE CROPPED PLATE
# ═══════════════════════════════════════════════════════════════════════════════

def picture_versions(crop):
    """The plate picture, plus clearer versions to try when the first read is not sure."""
    scale = min(4.0, max(1.0, 160 / crop.shape[0]))       # small plates are enlarged
    big = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    big = cv2.copyMakeBorder(big, 16, 16, 16, 16, cv2.BORDER_REPLICATE)  # room around text
    yield big
    gray = cv2.cvtColor(big, cv2.COLOR_BGR2GRAY)          # more contrast: dust, shadow, night
    contrast = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(4, 4)).apply(gray)
    yield cv2.cvtColor(contrast, cv2.COLOR_GRAY2BGR)
    soft = cv2.GaussianBlur(big, (0, 0), 3)               # sharpen a slight blur
    yield cv2.addWeighted(big, 1.8, soft, -0.8, 0)


def ocr_once(picture, ocr):
    """One PaddleOCR run. Returns (text in reading order, lowest score)."""
    pieces = []
    for result in ocr.predict(input=np.ascontiguousarray(picture)):
        for text, score, poly in zip(result["rec_texts"], result["rec_scores"], result["rec_polys"]):
            # ASCII only: a stray symbol would crash print() on the Windows console
            text = str(text).encode("ascii", "ignore").decode().strip()
            letters = re.sub(r"[^A-Z0-9]", "", text.upper())
            if not letters or (letters == "IND" and len(text) <= 4):
                continue                                  # the small IND mark
            poly = np.array(poly)
            pieces.append({"x": poly[:, 0].min(), "y": poly[:, 1].mean(),
                           "h": np.ptp(poly[:, 1]), "text": text, "score": float(score)})
    if not pieces:
        return "", 0.0

    # Reading order: top line first, then left to right (two-line truck plates).
    pieces.sort(key=lambda p: p["y"])
    lines = [[pieces[0]]]
    for piece in pieces[1:]:
        last = lines[-1][-1]
        if piece["y"] - last["y"] < 0.5 * max(last["h"], piece["h"]):
            lines[-1].append(piece)
        else:
            lines.append([piece])
    ordered = [p for line in lines for p in sorted(line, key=lambda p: p["x"])]
    return " ".join(p["text"] for p in ordered), min(p["score"] for p in ordered)


_flip_first = False     # FLIP_PLATE "auto": the way that gave the last clear read


def read_plate(crop, ocr):
    """Returns (number, raw_text, ocr_score, status)."""
    global _flip_first
    if FLIP_PLATE != "auto":
        return read_one_way(cv2.flip(crop, 1) if FLIP_PLATE else crop, ocr)

    results = []
    for flip in (_flip_first, not _flip_first):
        result = read_one_way(cv2.flip(crop, 1) if flip else crop, ocr)
        if result[3] == "OK":
            if flip != _flip_first:
                _log(f"Plate picture is {'mirrored' if flip else 'not mirrored'}, using that first from now on")
                _flip_first = flip
            return result
        results.append(result)
    return max(results, key=lambda r: (bool(r[0]), r[2]))


def read_one_way(crop, ocr):
    """read_plate for a crop that is already the right way round."""
    best_rank, best = None, ("", "", 0.0, "NO_TEXT")
    for picture in picture_versions(crop):
        raw, score = ocr_once(picture, ocr)
        if not raw:
            continue
        number, changes, sure = clean_plate_text(raw)
        good = sure and score >= MIN_OCR_SCORE
        rank = (good, bool(number), -changes, score)
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best = (number, raw, round(score, 3), "OK" if good else "CHECK")
        if good and changes == 0 and score >= 0.95:
            break                                         # clear answer, skip the other versions
    return best


# ═══════════════════════════════════════════════════════════════════════════════
# STEP 3: MASK R-CNN FINDS THE PLATE
# ═══════════════════════════════════════════════════════════════════════════════

def plate_crops(image, labels):
    """Cut out every VEHICLE_NUMBER_ROI box. Returns [(crop, score)], best score first."""
    height, width = image.shape[:2]
    crops = []
    for score, y1, y2, x1, x2, class_name, *_ in labels:   # order from INFERENCE.run_inference
        if str(class_name) != TARGET_CLASS or float(score) < CONFIDENCE_THRESHOLD:
            continue
        pad_x = int(max(1, int(x2) - int(x1)) * PADDING_RATIO)
        pad_y = int(max(1, int(y2) - int(y1)) * PADDING_RATIO)
        left, top = max(0, int(x1) - pad_x), max(0, int(y1) - pad_y)
        right, bottom = min(width, int(x2) + pad_x), min(height, int(y2) + pad_y)
        if right <= left or bottom <= top:
            continue
        crop = image[top:bottom, left:right].copy()
        crops.append((crop, float(score)))
    return sorted(crops, key=lambda c: c[1], reverse=True)


# ═══════════════════════════════════════════════════════════════════════════════
# READER
# ═══════════════════════════════════════════════════════════════════════════════

def _result(uid, status, number="", raw_text="", ocr_confidence=0.0,
            detection_confidence=0.0, crop_path="") -> dict:
    return {"action": "plate_result", "uid": uid, "number": number, "status": status,
            "raw_text": raw_text, "ocr_confidence": ocr_confidence,
            "detection_confidence": detection_confidence, "crop_path": crop_path}


def ocr_device() -> str:
    """'gpu:0' when USE_GPU is on and Paddle can really use the GPU, else 'cpu'."""
    if not USE_GPU:
        return "cpu"
    try:
        import paddle
        if not paddle.device.is_compiled_with_cuda():
            _log("PaddleOCR on CPU: this is the CPU build of paddle, install paddlepaddle-gpu", "warning")
        elif paddle.device.cuda.device_count() <= GPU_ID:
            _log(f"PaddleOCR on CPU: GPU {GPU_ID} not found", "warning")
        else:
            return f"gpu:{GPU_ID}"
    except Exception as e:
        _log(f"PaddleOCR on CPU: GPU check failed: {e}", "warning")
    return "cpu"


class PlateReader:

    def __init__(self):
        self.model = None
        self.ocr   = None

    def load(self):
        """Load both models once. Raises if that fails; the next request tries again."""
        if self.model is None:
            from DEPENDANT.INFERENCE import MASKRCNN      # torch first, then paddle
            _log("Loading Mask R-CNN model...")
            t0 = time.time()
            self.model = MASKRCNN("NumberPlate", MODEL_CONFIG_PATH, MODEL_PATH, MODEL_FILE,
                                  CONFIDENCE_THRESHOLD, CLASS_JSON,
                                  debugMode=not USE_GPU,       # True forces CPU in INFERENCE.py
                                  GPU_ID=GPU_ID)
            _log(f"Mask R-CNN ready on {self.model.predictor.cfg.MODEL.DEVICE} in {time.time() - t0:.1f}s")
        if self.ocr is None:
            device = ocr_device()
            try:
                self.ocr = self._load_ocr(device)
            except Exception:
                if device == "cpu":
                    raise
                _log(f"PaddleOCR failed on {device}, using CPU instead:\n{traceback.format_exc()}", "error")
                self.ocr = self._load_ocr("cpu")

    @staticmethod
    def _load_ocr(device):
        from paddleocr import PaddleOCR
        _log(f"Loading PaddleOCR (PP-OCRv6 {OCR_MODEL_SIZE}, {device})...")
        t0 = time.time()
        ocr = PaddleOCR(text_detection_model_name=f"PP-OCRv6_{OCR_MODEL_SIZE}_det",
                        text_recognition_model_name=f"PP-OCRv6_{OCR_MODEL_SIZE}_rec",
                        use_doc_orientation_classify=False, use_doc_unwarping=False,
                        use_textline_orientation=False, enable_mkldnn=False, device=device)
        # One blank read: a GPU / CUDA problem shows up here, not on a truck.
        list(ocr.predict(input=np.full((64, 256, 3), 255, np.uint8)))
        _log(f"PaddleOCR ready on {device} in {time.time() - t0:.1f}s")
        return ocr

    def read(self, uid: str, image_path: str) -> dict:
        """Read the plate in one vehicle photo. Never raises."""
        try:
            image = cv2.imread(image_path)
            if image is None:
                _log(f"{uid}: vehicle photo missing or unreadable: {image_path}", "warning")
                return _result(uid, "NO_IMAGE")

            self.load()
            t0 = time.time()
            _, labels = self.model.run_inference(image)
            crops = plate_crops(image, labels)
            _log(f"{uid}: {len(crops)} plate(s) found in {os.path.basename(image_path)}")
            if not crops:
                return _result(uid, "NO_PLATE")

            best_rank, best = None, None
            for i, (crop, det_score) in enumerate(crops, start=1):
                try:
                    number, raw, ocr_score, status = read_plate(crop, self.ocr)
                except Exception:
                    _log(f"{uid}: OCR failed on plate {i}:\n{traceback.format_exc()}", "error")
                    number, raw, ocr_score, status = "", "", 0.0, "ERROR"

                crop_path = self._save_crop(uid, i, number, crop)
                _log(f"{uid}: plate {i} -> number='{number}' status={status} "
                     f"raw='{raw}' ocr={ocr_score} detection={det_score:.3f}")

                rank = (status == "OK", bool(number), ocr_score)
                if best_rank is None or rank > best_rank:
                    best_rank = rank
                    best = _result(uid, status, number, raw, ocr_score,
                                   round(det_score, 3), crop_path)
            _log(f"{uid}: RESULT number='{best['number']}' status={best['status']} "
                 f"({time.time() - t0:.1f}s)")
            return best
        except Exception:
            _log(f"{uid}: plate reading failed:\n{traceback.format_exc()}", "error")
            return _result(uid, "ERROR")

    @staticmethod
    def _save_crop(uid, index, number, crop) -> str:
        path = os.path.join(PLATE_IMG_PATH, f"{uid}_{index:02d}_{number or 'UNREAD'}.jpg")
        try:
            os.makedirs(PLATE_IMG_PATH, exist_ok=True)
            if cv2.imwrite(path, crop):
                return path
            _log(f"{uid}: could not save crop {path}", "error")
        except Exception:
            _log(f"{uid}: could not save crop {path}:\n{traceback.format_exc()}", "error")
        return ""


# ═══════════════════════════════════════════════════════════════════════════════
# SERVICE
# ═══════════════════════════════════════════════════════════════════════════════

def check_setup():
    """Report a missing package or model file at startup, not on the first truck."""
    ok = True
    for package in ("detectron2", "paddleocr", "paddle"):
        if importlib.util.find_spec(package) is None:
            _log(f"SETUP: python package '{package}' is not installed", "error")
            ok = False
    for path in (MODEL_CONFIG_PATH, os.path.join(MODEL_PATH, MODEL_FILE), CLASS_JSON):
        if not os.path.isfile(path):
            _log(f"SETUP: file not found: {path}", "error")
            ok = False
    try:
        with open(CLASS_JSON, "r") as f:
            if TARGET_CLASS not in json.load(f).values():
                _log(f"SETUP: class {TARGET_CLASS} is not in {CLASS_JSON} - no plate can be found", "error")
                ok = False
    except FileNotFoundError:
        pass                                              # already reported above
    except Exception as e:
        _log(f"SETUP: could not read {CLASS_JSON}: {e}", "error")
        ok = False
    if ok:
        _log("Setup check OK")


def photo_complete(path: str) -> bool:
    """CAM_CAPTURE may still be writing: a finished JPEG ends with the bytes FF D9."""
    try:
        with open(path, "rb") as f:
            f.seek(-2, os.SEEK_END)
            return f.read() == b"\xff\xd9"
    except OSError:                                       # missing, empty or locked
        return False


def wait_for_image(path: str, timeout: float = IMAGE_WAIT_TIMEOUT) -> bool:
    deadline = time.time() + timeout
    while not photo_complete(path):
        if time.time() > deadline:
            return False
        time.sleep(0.2)
    return True


def lower_priority():
    """Low CPU priority: reading a plate must not slow down the sampling AI."""
    try:
        if os.name == "nt":
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            kernel32.SetPriorityClass.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
            if not kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x4000):  # BELOW_NORMAL
                _log("Could not lower the CPU priority", "warning")
        else:
            os.nice(10)
    except Exception as e:
        _log(f"Could not lower the CPU priority: {e}", "warning")


def run_service():
    from DEPENDANT.MQTT import MQTT

    lower_priority()
    check_setup()
    mqtt = MQTT("OCR")
    mqtt.subscribe(TOPIC_IN)
    reader = PlateReader()
    _log("Waiting for MAIN_MANAGER")

    while True:
        msg = mqtt.pop(TOPIC_IN)
        if not msg:
            time.sleep(0.1)
            continue
        action = msg.get("action")
        if action == "bypass":
            _log("OCR is switched off (NUMBER_PLATE_OCR_ENABLED = False in MAIN_MANAGER.py)")
            continue
        if action == "load_models":
            try:
                reader.load()
                _log("Models loaded, ready for vehicles")
            except Exception:
                _log(f"Models could not be loaded, will try again on the next vehicle:\n"
                     f"{traceback.format_exc()}", "error")
            continue
        if action != "read_plate":
            _log(f"Ignoring unknown request: {msg}", "warning")
            continue

        uid, image_path = msg.get("uid"), msg.get("image_path") or ""
        _log(f"{uid}: request received for {image_path}")
        wait_for_image(image_path)
        mqtt.publish(TOPIC_OUT, reader.read(uid, image_path))


def run_by_hand(target: str):
    target = os.path.expanduser(target)
    if os.path.isdir(target):
        files = sorted(os.path.join(target, n) for n in os.listdir(target)
                       if n.lower().endswith((".jpg", ".jpeg", ".png")))
    else:
        files = [target]
    _log(f"Manual test: {len(files)} photo(s), crops go to {PLATE_IMG_PATH}")

    reader, counts = PlateReader(), {}
    for path in files:
        result = reader.read(os.path.splitext(os.path.basename(path))[0], path)
        counts[result["status"]] = counts.get(result["status"], 0) + 1
    _log("Done. " + ", ".join(f"{k}: {v}" for k, v in counts.items()))


def main():
    if len(sys.argv) > 1:
        run_by_hand(sys.argv[1])
        return
    while True:
        try:
            run_service()
        except Exception:
            _log(f"Service crashed, restarting in 5s:\n{traceback.format_exc()}", "error")
            time.sleep(5)


if __name__ == "__main__":
    main()
