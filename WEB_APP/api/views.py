import json
import os
import shutil
import csv
import threading
import time
import uuid

from django.contrib.auth.decorators import login_required
from django.db.models import F, Func, Max, Subquery, OuterRef, Value, DateTimeField, CharField
from django.http import JsonResponse, HttpResponse, FileResponse
from django.utils.decorators import method_decorator
from django.utils import timezone
from django.views.generic import TemplateView
from django.views.decorators.csrf import csrf_exempt
from django.db.models.functions import Greatest, Concat
from django.utils.timezone import is_aware, make_naive, make_aware
from django.contrib import messages

from api.models import *
from accounts.decorators import password_expiry_required
from accounts.MQTT import MQTT
from datetime import datetime
from urllib.parse import unquote, urlparse

# Create your views here.

def build_rfid_key(rfids, uid=None):
    if isinstance(rfids, str):
        rfids = rfids.split("|")

    rfids = [r.strip() for r in rfids if r and r.strip()]
    rfids = sorted(set(rfids))

    if not rfids:
        return uid or ""

    if len(rfids) == 1:
        return f"{rfids[0]}|{uid}" if uid else rfids[0]

    return "|".join(rfids)

def to_naive(dt):
    if dt is None:
        return None
    return make_naive(dt) if is_aware(dt) else dt

def max_datetime(a, b):
    a = to_naive(a)
    b = to_naive(b)

    if a is None and b is None:
        return None
    if a is None:
        return b
    if b is None:
        return a
    return a if a > b else b

def parse_last_ping(value):
    if not value:
        return None
    try:
        dt = make_naive(value) if is_aware(value) else value
        return dt.strftime("%d-%m-%Y %I:%M%p")
    except ValueError:
        return None

# ─────────────────────────────────────────────────────────────────────────────
# WEB_APP/api/views.py  —  PRINT ENDPOINTS (replace the existing versions)
#
# Why this changed:
#   PRINTER.py reads  msg.get("pdf_url")  and  msg.get("dtstamp").
#   The old web endpoints published  vehicle_number / vendor_name / dtstamp
#   and NO pdf_url — so every browser-triggered print reached the board with
#   Eth_0 = ""  (blank QR code), while MAIN_MANAGER's jobs were fine.
#
#   The dtstamp format also differed:
#       MAIN_MANAGER : 20260819102918      (%Y%m%d%H%M%S)
#       WEB_APP      : 19/08/2026 09:54    (%d/%m/%Y %H:%M)  <- the "spaces"
#   Both are now normalised to %Y%m%d%H%M%S.
# ─────────────────────────────────────────────────────────────────────────────



# from .models import VEHICLE_MASTER, VENDOR_MASTER, VEHICLE_LOGS
# from DEPENDANT.MQTT import MQTT
# from .utils import build_rfid_key
# (keep whatever imports the file already has — nothing new is required)

PRINT_DT_FORMAT = "%Y%m%d%H%M%S"


def _fmt_dtstamp(value=None) -> str:
    """Always return a space-free YYYYMMDDHHMMSS stamp."""
    if isinstance(value, datetime):
        return value.strftime(PRINT_DT_FORMAT)
    text = (value or "").strip()
    if not text:
        return datetime.now().strftime(PRINT_DT_FORMAT)
    for fmt in (PRINT_DT_FORMAT, "%d/%m/%Y %H:%M", "%d/%m/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).strftime(PRINT_DT_FORMAT)
        except ValueError:
            continue
    return "".join(text.split())

def _parse_sample_info(raw):
    """SAMPLE_INFO is free-form JSON text — never let a bad row 500 the page."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None

def _lookup_pdf_url(vehicle_number: str = "", rfid_key: str = "") -> str:
    """
    Find the secured PDF link for a vehicle. Tries the exact RFID row first
    (that is how MAIN_MANAGER resolves it), then falls back to any row with
    the same vehicle number that already has a PDF.
    """
    if rfid_key:
        row = VEHICLE_MASTER.objects.filter(rfid=rfid_key).exclude(pdf_url__isnull=True)\
                                    .exclude(pdf_url="").first()
        if row and row.pdf_url:
            return row.pdf_url.strip()

    if vehicle_number:
        row = VEHICLE_MASTER.objects.filter(vehicle_number=vehicle_number)\
                                    .exclude(pdf_url__isnull=True).exclude(pdf_url="")\
                                    .order_by("id").first()
        if row and row.pdf_url:
            return row.pdf_url.strip()

    return ""
    
@method_decorator([login_required], name='dispatch') # password_expiry_required
class APIDashboardView(TemplateView):
    template_name = 'dashboards/api_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['message'] = 'Welcome to the API Dashboard'
        return context
    
def serve_file(request):
    file_param = request.GET.get('file')
    if not file_param:
        return HttpResponse("File parameter missing", status=400)

    # Direct decode (NO urlparse)
    file_path = unquote(file_param)

    # Fix malformed paths
    file_path = file_path.replace("c://", "c:/")
    file_path = file_path.replace("//", "/")
    file_path = os.path.normpath(file_path)

    print("FINAL PATH:", file_path)  # debug

    if os.path.exists(file_path):
        try:
            ext = os.path.splitext(file_path)[1].lower()
            content_type = 'image/jpeg' if ext in ['.jpg', '.jpeg'] else 'application/octet-stream'
            return FileResponse(open(file_path, 'rb'), content_type=content_type)
        except Exception as e:
            return HttpResponse(f"Error reading file: {str(e)}", status=500)
    else:
        return HttpResponse(
            f"Image file not found on this server: {file_path}",
            status=404,
            content_type='text/plain'
        )
    
def live_ip_camera(request):
    try: 
        camera_paths = [
            "/home/coal_sampling_vikram/VIKRAM_COAL_SAMPLING/PRODUCTION_CODE/COAL_SAMPLING/DEBUG/TEMP_IMG/CAM3_REDUCED.jpg",
            "/home/coal_sampling_vikram/VIKRAM_COAL_SAMPLING/PRODUCTION_CODE/COAL_SAMPLING/DEBUG/TEMP_IMG/CAM2_REDUCED.jpg",
            "/home/coal_sampling_vikram/VIKRAM_COAL_SAMPLING/PRODUCTION_CODE/COAL_SAMPLING/DEBUG/TEMP_IMG/CAM1_REDUCED.jpg",
        ]
        # camera_paths = [
        #     "/home/deepali/OMKAR/CODES/COAL_SAMPLING/COAL_SAMPLING/TEMP_IMG/CAM1/CAM1_1774424054126.jpg",
        #     "/home/deepali/OMKAR/CODES/COAL_SAMPLING/COAL_SAMPLING/TEMP_IMG/CAM2/CAM2_1773298529500.jpg",
        #     "/home/deepali/OMKAR/CODES/COAL_SAMPLING/COAL_SAMPLING/TEMP_IMG/CAM3/CAM3_1774424056125.jpg",
        # ]
        
        cameras = []
        for i, path in enumerate(camera_paths, start=1):
            if os.path.exists(path):
                cameras.append({
                    "camera_id": i,
                    "camera_name": f"Camera {i}",
                    "image_url": f'/api/serve-file?file={path}&t={timezone.now().timestamp()}',
                    "has_image": True,
                    "status": "online"
                })
            else:
                cameras.append({
                    "camera_id": i,
                    "camera_name": f"Camera {i}",
                    "image_url": "",
                    "has_image": False,
                    "status": "no_image"
                })
        
        return JsonResponse({
            "status": "success", 
            "cameras": cameras,
            "timestamp": timezone.now().isoformat()
        })
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)
    
def add_vehicle(request):
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Invalid request method"}, status=405)

    try:
        data = json.loads(request.body)

        rfid = data.get("rfid")
        vehicle_number = data.get("vehicleNumber")
        vendor_name = data.get("vendorName")
        vendor_code = data.get("vendorCode")

        if not rfid or not vehicle_number or not vendor_code:
            return JsonResponse({
                "success": False,
                "error": "Missing required fields"
            }, status=400)

        # Create or update vendor
        vendor_obj, created = VENDOR_MASTER.objects.get_or_create(
            vendor_code=vendor_code,
            defaults={
                "vendor_name": vendor_name,
                "create_time": timezone.now()
            }
        )

        # If vendor exists but name changed
        # Update only if explicitly provided (new vendor case)
        if vendor_name:
            if created:
                vendor_obj.vendor_name = vendor_name
            else:
                # Optional: update only if fields empty
                if not vendor_obj.vendor_name:
                    vendor_obj.vendor_name = vendor_name

            vendor_obj.save()

        # Create or update vehicle
        # Store exactly what MAIN_MANAGER logged in VEHICLE_LOGS.RFIDS and polls for.
        # Re-keying here re-sorts "UID|TAG" and breaks the match.
        rfid_key = (rfid or "").strip()

        VEHICLE_MASTER.objects.update_or_create(
            rfid=rfid_key,
            defaults={
                "vehicle_number": vehicle_number,
                "vendor_code": vendor_code,
                "create_time": timezone.now()
            }
        )

        return JsonResponse({
            "success": True,
            "message": "Vehicle added/updated successfully",
            "vehicle_no": vehicle_number
        })

    except Exception as e:
        return JsonResponse({
            "success": False,
            "error": str(e)
        }, status=500)

# Custom LOCATE function for MySQL
class Locate(Func):
    function = 'LOCATE'
    arity = 2

@csrf_exempt
def fetch_history_data(request):
    page = int(request.GET.get("page", 1))
    per_page = int(request.GET.get("per_page", 12))

    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    vehicle_number = request.GET.get('vehicle_number')
    vendor_name = request.GET.get('vendor_name')

    # ---- Date Parsing ----
    try:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    except Exception:
        return JsonResponse({'error': 'Invalid date format'}, status=400)

    # ---- Subquery: Match RFID inside pipe-separated string ----
    vehicle_master_qs = VEHICLE_MASTER.objects.filter(
        rfid=OuterRef('rfids')
    )

    # ---- Subquery: Vendor from vehicle ----
    # vehicle_master_qs = VEHICLE_MASTER.objects.filter(
    #     rfid=OuterRef('rfids')
    # ).filter(match__gt=0)

    vendor_master_qs = VENDOR_MASTER.objects.filter(
        vendor_code=OuterRef('vendor_code')
    )

    # ---- Main Query ----
    queryset = VEHICLE_LOGS.objects.filter(status="COMPLETED").filter(
        create_time__date__gte=start_dt,
        create_time__date__lte=end_dt,
    ).annotate(
        vehicle_number=Subquery(vehicle_master_qs.values('vehicle_number')[:1]),
        vendor_code=Subquery(vehicle_master_qs.values('vendor_code')[:1]),
    ).annotate(
        vendor_name=Subquery(vendor_master_qs.values('vendor_name')[:1]),
    ).order_by("-create_time")

    # ---- Filters (after annotation) ----
    if vehicle_number:
        queryset = queryset.filter(vehicle_number__icontains=vehicle_number)

    if vendor_name:
        queryset = queryset.filter(vendor_name__icontains=vendor_name)

    total = queryset.count()
    start = (page - 1) * per_page
    end = start + per_page
    queryset = queryset[start:end]

    results = []
    for idx, row in enumerate(queryset, start=1):
        # ── Cycle timing ─────────────────────────────────────────────────────
        info = _parse_sample_info(row.sample_info)
        cycle_start, cycle_end = _cycle_window(row, info)

        cycle_time = ""
        if cycle_start and cycle_end and cycle_end >= cycle_start:
            secs = int((cycle_end - cycle_start).total_seconds())
            cycle_time = f"{secs // 60:02d}:{secs % 60:02d}"

        results.append({
            "sno": idx,
            # kept: sendPrintData() and the CSV export both read datetimestamp
            "datetimestamp": cycle_start.strftime("%Y-%m-%d %H:%M:%S") if cycle_start else None,
            "cycle_start":   cycle_start.strftime("%Y-%m-%d %H:%M:%S") if cycle_start else None,
            "cycle_end":     cycle_end.strftime("%Y-%m-%d %H:%M:%S") if cycle_end else None,
            "cycle_time":    cycle_time,
            "vehicle_number": row.vehicle_number,
            "vendor_name": row.vendor_name,
            "vendor_code": row.vendor_code,
            "vehicle_image": f"/api/serve-file?file={row.vehicle_img_path}" if row.vehicle_img_path else None,
            "sample_1_image": f"/api/serve-file?file={row.sample_1_img_path}" if row.sample_1_img_path else None,
            "sample_2_image": f"/api/serve-file?file={row.sample_2_img_path}" if row.sample_2_img_path else None,
            "sample_3_image": f"/api/serve-file?file={row.sample_3_img_path}" if row.sample_3_img_path else None,
            "report_path": row.report_path if row.report_path else None,
            "bucket_no": row.bucket_no,
            "sample_info": info,
        })

    return JsonResponse({
        "data": results,
        "vehicle_number": vehicle_number,
        "vendor_name": vendor_name,
        "total": total,
        "page": page,
        "per_page": per_page
    })

@csrf_exempt
def download_history_data(request):
    try:
        start_date = request.GET.get('start_date')
        end_date = request.GET.get('end_date')
        vehicle_number = request.GET.get('vehicle_number')
        vendor_name = request.GET.get('vendor_name')

        # ---- Date Parsing ----
        try:
            start_dt = datetime.strptime(start_date, "%Y-%m-%d")
            end_dt = datetime.strptime(end_date, "%Y-%m-%d")
        except Exception:
            return JsonResponse({'error': 'Invalid date format'}, status=400)

        # ---- SAME QUERY AS fetch_history_data ----
        vehicle_master_qs = VEHICLE_MASTER.objects.filter(
            rfid=OuterRef('rfids')
        )

        vendor_master_qs = VENDOR_MASTER.objects.filter(
            vendor_code=OuterRef('vendor_code')
        )

        queryset = VEHICLE_LOGS.objects.filter(status="COMPLETED").filter(
            create_time__date__gte=start_dt,
            create_time__date__lte=end_dt,
        ).annotate(
            vehicle_number=Subquery(vehicle_master_qs.values('vehicle_number')[:1]),
            vendor_code=Subquery(vehicle_master_qs.values('vendor_code')[:1]),
        ).annotate(
            vendor_name=Subquery(vendor_master_qs.values('vendor_name')[:1]),
        ).order_by("create_time")

        if vehicle_number:
            queryset = queryset.filter(vehicle_number__icontains=vehicle_number)

        if vendor_name:
            queryset = queryset.filter(vendor_name__icontains=vendor_name)

        # ---- CSV RESPONSE ----
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="history_data.csv"'

        writer = csv.writer(response)

        # Header (same as UI)
        writer.writerow([
            "SNo",
            "Cycle Start",
            "Cycle End",
            "Cycle Time (MM:SS)",
            "Vehicle Number",
            "Vendor Name",
            "Vendor Code",
            "Bucket Number"
        ])

        for idx, row in enumerate(queryset, start=1):
            cycle_start = row.create_time
            cycle_end   = getattr(row, "update_time", None)
            cycle_time  = ""
            if cycle_start and cycle_end and cycle_end >= cycle_start:
                secs = int((cycle_end - cycle_start).total_seconds())
                cycle_time = f"{secs // 60:02d}:{secs % 60:02d}"

            writer.writerow([
                idx,
                cycle_start.strftime("%Y-%m-%d %H:%M:%S") if cycle_start else "",
                cycle_end.strftime("%Y-%m-%d %H:%M:%S") if cycle_end else "",
                cycle_time,
                row.vehicle_number,
                row.vendor_name,
                row.vendor_code,
                row.bucket_no
            ])

        return response

    except Exception as e:
        return HttpResponse(str(e), status=500)

@csrf_exempt
def vehicle_master(request):
    try:
        page = int(request.GET.get("page", 1))
        per_page = int(request.GET.get("per_page", 12))

        queryset = VEHICLE_MASTER.objects.all().order_by("rfid")

        total = queryset.count()
        start = (page - 1) * per_page
        end = start + per_page

        vehicles = queryset[start:end]

        data = []
        for idx, v in enumerate(vehicles, start=1):
            vendor = VENDOR_MASTER.objects.filter(vendor_code=v.vendor_code).first()

            data.append({
                "sno": idx,
                "rfid": v.rfid,
                "vehicle_number": v.vehicle_number,
                "vendor_code": v.vendor_code,
                "vendor_name": vendor.vendor_name if vendor else None
            })

        return JsonResponse({
            "data": data,
            "total": total,
            "page": page,
            "per_page": per_page
        })

    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)
    
@csrf_exempt
def edit_vehicle_master(request):
    if request.method != "POST":
        return JsonResponse({"success": False}, status=405)

    try:
        data = json.loads(request.body)

        rfid = data.get("rfid")

        vehicle = VEHICLE_MASTER.objects.filter(rfid=rfid).first()
        if not vehicle:
            return JsonResponse({"success": False, "error": "RFID not found"})

        vehicle.vehicle_number = data.get("vehicle_number")
        vehicle.vendor_code = data.get("vendor_code")
        vehicle.save()

        # update vendor
        vendor, _ = VENDOR_MASTER.objects.update_or_create(
            vendor_code=data.get("vendor_code"),
            defaults={"vendor_name": data.get("vendor_name")}
        )

        return JsonResponse({"success": True})

    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)})
    
@csrf_exempt
def upload_vehicle_master(request):
    if request.method != "POST":
        return JsonResponse({"success": False}, status=405)

    try:
        rows = json.loads(request.body)

        for row in rows:
            vendor, _ = VENDOR_MASTER.objects.update_or_create(
                vendor_code=row["vendor_code"],
                defaults={"vendor_name": row.get("vendor_name")}
            )

            VEHICLE_MASTER.objects.update_or_create(
                rfid=row["rfid"],
                defaults={
                    "vehicle_number": row["vehicle_number"],
                    "vendor_code": row["vendor_code"]
                }
            )

        return JsonResponse({"success": True})

    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)})

@csrf_exempt
def download_vehicle_master(request):
    try:
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="vehicle_master.csv"'

        writer = csv.writer(response)

        # Header
        writer.writerow(["RFID", "Vehicle Number", "Vendor Name", "Vendor Code"])

        vehicles = VEHICLE_MASTER.objects.all().order_by("rfid")

        for v in vehicles:
            vendor = VENDOR_MASTER.objects.filter(vendor_code=v.vendor_code).first()

            writer.writerow([
                v.rfid,
                v.vehicle_number,
                vendor.vendor_name if vendor else "",
                v.vendor_code
            ])

        return response

    except Exception as e:
        return HttpResponse(str(e), status=500)

@csrf_exempt
def health_status(request):
    queryset = (
        HEALTH_STATUS.objects.filter()
        .values()
        .order_by("ip")
    )
    results = {}
    devices = {}
    for idx, row in enumerate(queryset, start=1):
        if row["location"] not in list(devices.keys()):
            devices[row["location"]] = {}
            if row["device_type"] not in devices[row["location"]]:
                devices[row["location"]][row["device_type"]] = [row["ip"]]
            else:
                devices[row["location"]][row["device_type"]].append(row["ip"])
        else:
            if row["device_type"] not in devices[row["location"]]:
                devices[row["location"]][row["device_type"]] = [row["ip"]]
            else:
                devices[row["location"]][row["device_type"]].append(row["ip"])

        results[f'{row["location"]} {row["device_type"]} {len(devices[row["location"]][row["device_type"]])}'] = {
            "type": row.get("device_type"),
            "ip": row.get("ip"),
            "cam_serial": row.get("camera_serial_number") or None,
            "status": row.get("status"),
            "last_ping": parse_last_ping(row.get("last_ping")),
            "top": row.get("top"),
            "left": row.get("left"),
        }

    return JsonResponse({
        "data": results,
    })

def _naive_local(dt):
    """Aware or naive in, naive local out. Nothing downstream compares tz-aware
    to tz-naive, which is the classic way this arithmetic dies silently."""
    if dt is None:
        return None
    try:
        if timezone.is_aware(dt):
            return timezone.localtime(dt).replace(tzinfo=None)
    except Exception:
        pass
    return dt


def _parse_stamp(value):
    """Accept a datetime or a 'YYYY-MM-DD HH:MM:SS' string; return naive local."""
    if not value:
        return None
    if isinstance(value, datetime):
        return _naive_local(value)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(str(value), fmt)
        except ValueError:
            continue
    return None


def _cycle_window(vehicle_log, info=None):
    """
    (start, end) for one session, both naive local, either may be None.

    Preferred anchors are the manager's explicit marks: barrier open to cycle
    stop, which is the span the operator actually experiences. CREATE_TIME /
    UPDATE_TIME are the fallback for sessions recorded before the manager was
    stamping these, so old history rows keep showing a sensible duration.
    """
    start = end = None

    if isinstance(info, dict):
        start = _parse_stamp(info.get("cycle_started"))
        end   = _parse_stamp(info.get("cycle_ended"))

    if start is None:
        start = _parse_stamp(getattr(vehicle_log, "create_time", None))
    if end is None:
        end = _parse_stamp(getattr(vehicle_log, "update_time", None))

    return start, end

def _live_status_extras(vehicle_log):
    """
    Extra, additive fields for the dashboard status panel and the live truck map.

    The timing block no longer hides its failures. The previous version wrapped
    everything in a bare except and returned 0, so a broken clock was
    indistinguishable from a cycle that had just started.
    """
    extras = {
        "sample_info": None,
        "cycle_start": None,
        "cycle_end": None,
        "elapsed_seconds": 0,
        "elapsed_running": False,
    }
    if not vehicle_log:
        return extras

    info = None
    try:
        info = _parse_sample_info(vehicle_log.sample_info)
    except Exception as e:
        print(f"[WARN] _live_status_extras: sample_info unreadable: {e}")
    extras["sample_info"] = info

    try:
        start, end = _cycle_window(vehicle_log, info)

        if start:
            extras["cycle_start"] = start.strftime("%Y-%m-%d %H:%M:%S")
            stop = end or datetime.now()
            extras["elapsed_seconds"] = max(0, int((stop - start).total_seconds()))
            extras["elapsed_running"] = end is None

        if end:
            extras["cycle_end"] = end.strftime("%Y-%m-%d %H:%M:%S")

    except Exception as e:
        # Loud, not silent — a stuck 00:00 should be diagnosable from the log
        print(f"[WARN] _live_status_extras: elapsed calc failed: {e}")

    return extras

@csrf_exempt
def get_current_status(request):
    try:
        # ── Retake availability (always computed) ─────────────────────────────
        last_significant = VEHICLE_LOGS.objects.filter(
            status__in=["ERROR", "COMPLETED"]
        ).order_by("-create_time").first()

        retake_available = bool(last_significant and last_significant.status == "ERROR")
        last_error_uid   = last_significant.uid if retake_available else None

        # 1. Get active vehicle
        current_vehicle = VEHICLE_LOGS.objects.filter(status="IN_PROGRESS").first()

        if not current_vehicle:
            return JsonResponse({
                "status": "idle",
                "uid": None,
                "current_state": "IDLE",
                "vehicle_number": "NOT_FOUND",
                "vendor_name": "NOT_FOUND",
                "vendor_code": None,
                "add_vehicle": "NO",
                "emergency": None,
                "auto_manual": None,
                "retake_available": retake_available,
                "last_error_uid": last_error_uid,
                # "emergency": emergency,
                # "auto_manual": auto_manual,
                **_live_status_extras(current_vehicle),
            })

        vehicle_obj = None
        vendor_obj = None

        # 2. Extract RFIDs
        rfid_key = (current_vehicle.rfids or "").strip()
        vehicle_obj = VEHICLE_MASTER.objects.filter(rfid=rfid_key).first()

        # 3. Find first matching RFID
        vendor_obj = None
        if vehicle_obj:
            vendor_obj = VENDOR_MASTER.objects.filter(
                vendor_code=vehicle_obj.vendor_code
            ).first()

        # 4. If NO vehicle found → trigger ADD VEHICLE FLOW
        if not vehicle_obj:
            vendors = list(
                VENDOR_MASTER.objects.values("vendor_code", "vendor_name")
            )

            return JsonResponse({
                "status": "in_progress",
                "uid": current_vehicle.uid,
                "rfids": current_vehicle.rfids,
                "bucket_number": current_vehicle.bucket_no,
                "add_vehicle": "YES", 
                "vendors": vendors, 
                "current_state": "WAITING_FOR_VEHICLE_MASTER",
                "vehicle_number": None,
                "vendor_name": None,
                "vendor_code": None,
                "emergency": None,
                "auto_manual": None,
                "retake_available": retake_available,
                "last_error_uid": last_error_uid,
                # "emergency": emergency,
                # "auto_manual": auto_manual,
                **_live_status_extras(current_vehicle),
            })

        # 5. Get PLC state
        plc = PLC_COMM.objects.filter(uid=current_vehicle.uid).first()

        current_state = "UNKNOWN"
        emergency = None
        auto_manual = None

        if plc:
            current_state = plc.state
            emergency = plc.emergency
            auto_manual = plc.auto_manual

            if current_state == "HARD_BLOCKED_WAIT":
                return JsonResponse({
                    "status": "blocked",
                    "reason": "HARD_MATERIAL_BLOCKED",
                    "uid": current_vehicle.uid,
                    "current_state": current_state,
                    "vehicle_number": vehicle_obj.vehicle_number,
                    "vendor_name": vendor_obj.vendor_name if vendor_obj else None,
                    "retake_available": retake_available,
                    "last_error_uid": last_error_uid,
                    "emergency": emergency,
                    "auto_manual": auto_manual,
                    **_live_status_extras(current_vehicle),
                })
 
            if current_state == "VEHICLE_CONFIRM_WAIT":
                # Countdown is anchored on PLC_COMM.UPDATED, which the manager
                # stamps (naive local) when it enters this state and does not
                # touch again until the state changes.
                entered   = _parse_stamp(plc.updated)
                waited    = int((datetime.now() - entered).total_seconds()) if entered else 0
                remaining = max(0, VEHICLE_CONFIRM_TIMEOUT - max(0, waited))
                return JsonResponse({
                    "status": "blocked",
                    "reason": "VEHICLE_CONFIRM",
                    "uid": current_vehicle.uid,
                    "current_state": current_state,
                    "vehicle_number": vehicle_obj.vehicle_number,
                    "vendor_name": vendor_obj.vendor_name if vendor_obj else None,
                    "bucket_number": current_vehicle.bucket_no,
                    "confirm_timeout": VEHICLE_CONFIRM_TIMEOUT,
                    "confirm_remaining": remaining,
                    "retake_available": retake_available,
                    "last_error_uid": last_error_uid,
                    "emergency": emergency,
                    "auto_manual": auto_manual,
                    **_live_status_extras(current_vehicle),
                })

            if current_state == "AI_BLOCKED_WAIT":
                return JsonResponse({
                    "status": "blocked",
                    "reason": "AI_BLOCKED",
                    "uid": current_vehicle.uid,
                    "current_state": current_state,
                    "vehicle_number": vehicle_obj.vehicle_number,
                    "vendor_name": vendor_obj.vendor_name if vendor_obj else None,
                    "retake_available": retake_available,
                    "last_error_uid": last_error_uid,
                    "emergency": emergency,
                    "auto_manual": auto_manual,
                    **_live_status_extras(current_vehicle),
                })
            
            if emergency == "ACTIVE":
                return JsonResponse({
                    "status": "blocked",
                    "reason": "EMERGENCY_ACTIVE",
                    "uid": current_vehicle.uid,
                    "current_state": current_state,
                    "vehicle_number": vehicle_obj.vehicle_number,
                    "vendor_name": vendor_obj.vendor_name if vendor_obj else None,
                    "retake_available": retake_available,
                    "last_error_uid": last_error_uid,
                    "emergency": emergency,
                    "auto_manual": auto_manual,
                    **_live_status_extras(current_vehicle),
                })

            if auto_manual == "ACTIVE":
                return JsonResponse({
                    "status": "blocked",
                    "reason": "AUTO_MANUAL_ACTIVE",
                    "uid": current_vehicle.uid,
                    "current_state": current_state,
                    "vehicle_number": vehicle_obj.vehicle_number,
                    "vendor_name": vendor_obj.vendor_name if vendor_obj else None,
                    "retake_available": retake_available,
                    "last_error_uid": last_error_uid,
                    "emergency": emergency,
                    "auto_manual": auto_manual,
                    **_live_status_extras(current_vehicle),
                })

        # 6. Normal flow
        return JsonResponse({
            "status": "in_progress",
            "uid": current_vehicle.uid,
            "bucket_number": current_vehicle.bucket_no,
            "add_vehicle": "NO",
            "current_state": current_state,
            "vehicle_number": vehicle_obj.vehicle_number,
            "vendor_name": vendor_obj.vendor_name if vendor_obj else "NOT_FOUND",
            "vendor_code": vehicle_obj.vendor_code,
            "datetimestamp": current_vehicle.create_time.strftime("%d/%m/%Y %H:%M") if current_vehicle.create_time else "",
            "emergency": emergency,
            "auto_manual": auto_manual,
            "retake_available": retake_available,
            "last_error_uid": last_error_uid,
            **_live_status_extras(current_vehicle),
        })

    except Exception as e:
        print(f"[ERROR] get_current_status: {e}")
        return JsonResponse({
            "status": "error",
            "message": str(e)
        }, status=500)

@csrf_exempt
def stop_print_job(request):
    """Publish stop command to PRINTER service via MQTT."""
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Invalid request method"}, status=405)
    try:
        mqtt = MQTT("MANAGER_PRINT_STOP")
        mqtt.publish("manager/printer", {"action": "stop"})
        return JsonResponse({"success": True, "message": "Print stop sent"})
    except Exception as e:
        print(f"[ERROR] stop_print_job: {e}")
        return JsonResponse({"success": False, "error": str(e)}, status=500)

@csrf_exempt
def retake_failed_cycle(request):
    """Restart the last ERROR cycle with a new UID, disabling the RFID reader first."""
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Invalid request method"}, status=405)
    try:
        data = json.loads(request.body)
        uid  = data.get("uid")

        if not uid:
            return JsonResponse({"success": False, "error": "uid is required"}, status=400)

        log = VEHICLE_LOGS.objects.filter(uid=uid, status="ERROR").first()
        if not log:
            return JsonResponse({"success": False, "error": "No ERROR log found for this uid"}, status=404)

        # Extract real RFID tags: stored rfids may include old uid, strip it
        stored_rfids = log.rfids or ""
        rfid_parts   = [r.strip() for r in stored_rfids.split("|") if r.strip() and r.strip() != uid]

        # Generate a new unique UID (YYYYMMDDHHMMSSffffff)
        new_uid = datetime.now().strftime("%Y%m%d%H%M%S%f")

        mqtt = MQTT("MANAGER_RETAKE")
        # Tell RFID reader to stop scanning so it doesn't interfere
        mqtt.publish("manager/rfid", {"action": "disable_reading"})
        # Inject a synthetic RFID scan event into the main manager
        mqtt.publish("rfid/status", {"uid": new_uid, "rfids": rfid_parts})

        return JsonResponse({"success": True, "new_uid": new_uid})

    except Exception as e:
        print(f"[ERROR] retake_failed_cycle: {e}")
        return JsonResponse({"success": False, "error": str(e)}, status=500)

@csrf_exempt
def send_print_data(request):
    """Publish print job to PRINTER service via MQTT."""
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Invalid request method"}, status=405)

    try:
        data = json.loads(request.body)

        vehicle_number = (data.get("vehicle_number") or "").strip()
        vendor_name    = (data.get("vendor_name") or "").strip()
        dtstamp        = _fmt_dtstamp(data.get("dtstamp"))
        pdf_url        = (data.get("pdf_url") or "").strip()

        if not vehicle_number:
            return JsonResponse({"success": False, "error": "vehicle_number is required"}, status=400)

        # Resolve the secured PDF link — never publish a blank one.
        if not pdf_url:
            pdf_url = _lookup_pdf_url(vehicle_number=vehicle_number)

        if not pdf_url:
            return JsonResponse({
                "success": False,
                "error": f"No PDF link found for {vehicle_number}. "
                         f"Run the PDF sync for this vehicle before printing.",
            }, status=409)

        mqtt = MQTT("MANAGER_PRINT")
        mqtt.publish("manager/printer", {
            "action":         "send_data",
            "vehicle_number": vehicle_number,
            "vendor_name":    vendor_name,
            "dtstamp":        dtstamp,
            "pdf_url":        pdf_url,      # <-- the field PRINTER.py actually reads
        })

        return JsonResponse({
            "success": True,
            "message": "Print job sent",
            "dtstamp": dtstamp,
            "pdf_url": pdf_url,
        })

    except Exception as e:
        print(f"[ERROR] send_print_data: {e}")
        return JsonResponse({"success": False, "error": str(e)}, status=500)

@csrf_exempt
def print_current_vehicle(request):
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Invalid request method"}, status=405)
    try:
        current_vehicle = VEHICLE_LOGS.objects.filter(status="IN_PROGRESS").first()
        if not current_vehicle:
            return JsonResponse({"success": False, "error": "No vehicle currently in progress"}, status=404)

        rfid_key    = (current_vehicle.rfids or "").strip()
        vehicle_obj = VEHICLE_MASTER.objects.filter(rfid=rfid_key).first()
        vendor_obj  = None
        if vehicle_obj:
            vendor_obj = VENDOR_MASTER.objects.filter(vendor_code=vehicle_obj.vendor_code).first()

        vehicle_number = vehicle_obj.vehicle_number if vehicle_obj else current_vehicle.uid
        vendor_name    = vendor_obj.vendor_name if vendor_obj else ""
        dtstamp        = _fmt_dtstamp(current_vehicle.create_time)

        pdf_url = (vehicle_obj.pdf_url or "").strip() if vehicle_obj else ""
        if not pdf_url:
            pdf_url = _lookup_pdf_url(vehicle_number=vehicle_number, rfid_key=rfid_key)

        if not pdf_url:
            return JsonResponse({
                "success": False,
                "error": f"No PDF link stored for {vehicle_number} — nothing printed.",
                "vehicle_number": vehicle_number,
            }, status=409)

        mqtt = MQTT("MANAGER_PRINT")
        mqtt.publish("manager/printer", {
            "action":         "send_data",
            "vehicle_number": vehicle_number,
            "vendor_name":    vendor_name,
            "dtstamp":        dtstamp,
            "pdf_url":        pdf_url,
        })

        return JsonResponse({
            "success":        True,
            "message":        "Print job sent",
            "vehicle_number": vehicle_number,
            "vendor_name":    vendor_name,
            "dtstamp":        dtstamp,
            "pdf_url":        pdf_url,
        })

    except Exception as e:
        print(f"[ERROR] print_current_vehicle: {e}")
        return JsonResponse({"success": False, "error": str(e)}, status=500)
    
@csrf_exempt
def reset_system(request):
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Invalid request method"}, status=405)

    try:
        data = json.loads(request.body)
        uid = data.get("uid")

        # Mark the current vehicle log as ERROR.
        #
        # Fall back to "whatever is IN_PROGRESS" when the uid the browser sent
        # doesn't match: a stale uid used to mean nothing got marked, the call
        # still returned success, and the operator was left with a dead Retake
        # button and no ERROR row to retake.
        current_vehicle = None
        if uid:
            current_vehicle = VEHICLE_LOGS.objects.filter(
                uid=uid, status="IN_PROGRESS"
            ).first()

        if not current_vehicle:
            current_vehicle = VEHICLE_LOGS.objects.filter(
                status="IN_PROGRESS"
            ).order_by("-create_time").first()

        marked_uid = None
        if current_vehicle:
            current_vehicle.status        = "ERROR"
            current_vehicle.error_message = "System reset by user"
            current_vehicle.update_time   = timezone.now()
            current_vehicle.save()
            marked_uid = current_vehicle.uid

        # Reset PLC_COMM for whichever session we actually marked
        plc_uid = marked_uid or uid
        plc_comm = PLC_COMM.objects.filter(uid=plc_uid).first() if plc_uid else None
        if plc_comm:
            plc_comm.state                    = "IDLE"
            plc_comm.emergency                = None
            plc_comm.auto_manual              = None
            plc_comm.emergency_acknowledged   = False
            plc_comm.auto_manual_acknowledged = False
            plc_comm.user_approved_skip_cycles = False
            plc_comm.updated                  = timezone.now()
            plc_comm.save()

        return JsonResponse({
            "success":     True,
            "marked_uid":  marked_uid,
            "marked":      bool(marked_uid),
            "message": (
                f"Session {marked_uid} marked as ERROR. Ready to retake."
                if marked_uid else
                "No session was in progress — nothing to mark."
            ),
        })

    except Exception as e:
        print(f"Error in reset_system: {e}")
        return JsonResponse({"success": False, "error": str(e)}, status=500)

@csrf_exempt
def ai_position_decision(request):
    """
    Operator's answer to the 'AI cannot see clearly' popup.
 
    decision = "continue" -> manager picks a new position and keeps sampling
    decision = "manual"   -> operator collects by hand; manager closes the
                             session and marks it COMPLETED
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Invalid request method"}, status=405)
 
    try:
        data     = json.loads(request.body)
        uid      = (data.get("uid") or "").strip()
        decision = (data.get("decision") or "").strip().upper()
 
        if decision not in ("CONTINUE", "MANUAL"):
            return JsonResponse({"success": False,
                                 "error": "decision must be 'continue' or 'manual'"}, status=400)
 
        if not uid:
            return JsonResponse({"success": False, "error": "uid is required"}, status=400)

        # Only answer a session that is actually waiting
        plc = PLC_COMM.objects.filter(uid=uid).first()
        if not plc or plc.state not in ("AI_BLOCKED_WAIT", "HARD_BLOCKED_WAIT"):
            return JsonResponse({
                "success": False,
                "error": "This session is no longer waiting for a decision",
            }, status=409)

        # The web app talks to the manager through PLC_COMM, not MQTT —
        # MQTT is the script-to-script bus. A committed row cannot be lost
        # the way a QoS 0 publish from a short-lived client can.
        plc.ai_decision    = decision          # "CONTINUE" or "MANUAL"
        plc.ai_decision_at = timezone.now()
        plc.updated        = timezone.now()
        plc.save(update_fields=["ai_decision", "ai_decision_at", "updated"])

        return JsonResponse({"success": True, "decision": decision, "uid": uid})
 
    except Exception as e:
        print(f"[ERROR] ai_position_decision: {e}")
        return JsonResponse({"success": False, "error": str(e)}, status=500)

# Keep in step with VEHICLE_CONFIRM_TIMEOUT in SCRIPTS/MAIN_MANAGER.py
VEHICLE_CONFIRM_TIMEOUT  = 300   # 5 minutes
VEHICLE_CONFIRM_DECISION = "VEHICLE_CONFIRMED"

@csrf_exempt
def vehicle_presence_confirm(request):
    """
    Operator's YES on the 'Vehicle presence detected' popup.

    Written to PLC_COMM.AI_DECISION (same DB channel as the AI / hard-material
    popups). MAIN_MANAGER reads it in VEHICLE_CONFIRM_WAIT and continues the
    placement; if nothing arrives within VEHICLE_CONFIRM_TIMEOUT the manager
    rejects the truck.
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Invalid request method"}, status=405)

    try:
        data = json.loads(request.body or b"{}")
        uid  = (data.get("uid") or "").strip()

        if not uid:
            return JsonResponse({"success": False, "error": "uid is required"}, status=400)

        plc = PLC_COMM.objects.filter(uid=uid).first()
        if not plc or plc.state != "VEHICLE_CONFIRM_WAIT":
            return JsonResponse({
                "success": False,
                "error": "This session is no longer waiting for vehicle confirmation",
            }, status=409)

        # UPDATED is left alone on purpose: it anchors the countdown.
        plc.ai_decision    = VEHICLE_CONFIRM_DECISION
        plc.ai_decision_at = timezone.now()
        plc.save(update_fields=["ai_decision", "ai_decision_at"])

        return JsonResponse({"success": True, "uid": uid})

    except Exception as e:
        print(f"[ERROR] vehicle_presence_confirm: {e}")
        return JsonResponse({"success": False, "error": str(e)}, status=500)

@csrf_exempt
def dashboard_stats(request):
    """
    Daily counters for the dashboard stat tiles.

    Polled once every 30 s rather than on the 2 s status loop: these are
    aggregate table scans and get_current_status is already the busiest query
    on the box. Every figure is computed in Python from one small per-day
    fetch, which keeps it free of MySQL only_full_group_by problems.
    """
    from datetime import timedelta

    try:
        today     = datetime.now().date()
        yesterday = today - timedelta(days=1)

        def day_stats(day):
            rows = list(
                VEHICLE_LOGS.objects
                .filter(create_time__date=day)
                .values("status", "create_time", "update_time", "sample_info")
            )

            completed = [r for r in rows if r["status"] == "COMPLETED"]
            failed    = [r for r in rows if r["status"] == "ERROR"]
            running   = [r for r in rows if r["status"] == "IN_PROGRESS"]

            # Cycle duration = log opened (RFID read) -> log closed (completed)
            durations = []
            for r in completed:
                info = None
                try:
                    info = _parse_sample_info(r.get("sample_info"))
                except Exception:
                    pass

                s = e = None
                if isinstance(info, dict):
                    s = _parse_stamp(info.get("cycle_started"))
                    e = _parse_stamp(info.get("cycle_ended"))
                if s is None:
                    s = _parse_stamp(r["create_time"])
                if e is None:
                    e = _parse_stamp(r["update_time"])

                if s and e and e >= s:
                    durations.append(int((e - s).total_seconds()))

            last_fail = None
            if failed:
                stamps = [r["create_time"] for r in failed if r["create_time"]]
                if stamps:
                    last_fail = max(stamps).strftime("%H:%M")

            return {
                "arrived":     len(rows),
                "completed":   len(completed),
                "failed":      len(failed),
                "running":     len(running),
                "avg_seconds": int(sum(durations) / len(durations)) if durations else 0,
                "min_seconds": min(durations) if durations else 0,
                "max_seconds": max(durations) if durations else 0,
                "timed":       len(durations),
                "last_fail":   last_fail,
            }

        # Trailing 7 full days (excludes today, so the average isn't dragged
        # down by a day that is only half over)
        week_qs = VEHICLE_LOGS.objects.filter(
            create_time__date__gte=today - timedelta(days=7),
            create_time__date__lt=today,
        )
        week_arrived   = week_qs.count()
        week_completed = week_qs.filter(status="COMPLETED").count()

        return JsonResponse({
            "success":   True,
            "today":     day_stats(today),
            "yesterday": day_stats(yesterday),
            "week": {
                "arrived":       week_arrived,
                "completed":     week_completed,
                "avg_arrived":   round(week_arrived / 7.0, 1),
                "avg_completed": round(week_completed / 7.0, 1),
            },
        })

    except Exception as e:
        print(f"[ERROR] dashboard_stats: {e}")
        return JsonResponse({"success": False, "error": str(e)}, status=500)


# ════════════════════════════════════════════════════════════════════════════
# MANUAL AUGER CONTROL (dashboard)
#   POST /api/auger_control/   {"action": "move", "x": 0-100, "y": 0-100}
#                              {"action": "home"}
#   Sends manual_move / manual_home to PLC_SAMPLER and waits for its reply on
#   plc_sampler/manual_status (a topic MAIN_MANAGER does not listen to).
#   Refused while a vehicle session is IN_PROGRESS, and one command at a time.
# ════════════════════════════════════════════════════════════════════════════

AUGER_CMD_TOPIC     = "manager/plc_sampler"
AUGER_REPLY_TOPIC   = "plc_sampler/manual_status"
AUGER_REPLY_TIMEOUT = 180     # s — home (~60 s) + full X travel (~44 s) + margin
_auger_lock = threading.Lock()


def _wait_mqtt_connected(mqtt, timeout=5.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if mqtt.client.is_connected():
                return True
        except AttributeError:          # very old paho: no is_connected()
            time.sleep(1.0)
            return True
        time.sleep(0.05)
    return False


def _send_auger_command(payload: dict) -> dict:
    req_id = uuid.uuid4().hex[:12]
    mqtt = MQTT(f"DASH_AUGER_{req_id[:4]}")
    try:
        if not _wait_mqtt_connected(mqtt):
            return {"ok": False, "msg": "Could not connect to the MQTT broker"}

        mqtt.subscribe(AUGER_REPLY_TOPIC)
        time.sleep(0.3)                 # let the subscription settle

        # QoS 1 + wait, so the command is not lost the way a QoS 0 publish
        # from a short-lived client can be
        info = mqtt.client.publish(AUGER_CMD_TOPIC,
                                   json.dumps({**payload, "req_id": req_id}), qos=1)
        try:
            info.wait_for_publish(timeout=5)
        except TypeError:               # paho < 1.6 has no timeout argument
            info.wait_for_publish()

        end = time.time() + AUGER_REPLY_TIMEOUT
        while time.time() < end:
            msg = mqtt.pop(AUGER_REPLY_TOPIC)
            if msg and msg.get("req_id") == req_id:
                return msg
            if not msg:
                time.sleep(0.25)

        return {"ok": False,
                "msg": "No reply from the sampler — check that PLC_SAMPLER is running"}
    finally:
        try:
            mqtt.client.loop_stop()
            mqtt.client.disconnect()
        except Exception:
            pass


@csrf_exempt
@login_required
def auger_control(request):
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Invalid request method"}, status=405)

    try:
        data   = json.loads(request.body or b"{}")
        action = (data.get("action") or "").strip().lower()

        if action == "move":
            try:
                x = float(data.get("x"))
                y = float(data.get("y"))
            except (TypeError, ValueError):
                return JsonResponse({"success": False,
                                     "error": "Enter X and Y as numbers from 0 to 100"}, status=400)
            if not (0 <= x <= 100 and 0 <= y <= 100):
                return JsonResponse({"success": False,
                                     "error": "X and Y must be between 0 and 100 %"}, status=400)
            payload = {"action": "manual_move", "x": round(x, 1), "y": round(y, 1)}
        elif action == "home":
            payload = {"action": "manual_home"}
        else:
            return JsonResponse({"success": False,
                                 "error": "action must be 'move' or 'home'"}, status=400)

        # Never move the auger under a live sampling session
        if VEHICLE_LOGS.objects.filter(status="IN_PROGRESS").exists():
            return JsonResponse({"success": False,
                                 "error": "A vehicle is being sampled — auger control is "
                                          "only available when the system is idle"}, status=409)

        if not _auger_lock.acquire(blocking=False):
            return JsonResponse({"success": False,
                                 "error": "Another auger command is still running"}, status=409)
        try:
            reply = _send_auger_command(payload)
        finally:
            _auger_lock.release()

        ok = bool(reply.get("ok"))
        return JsonResponse({
            "success": ok,
            "message": reply.get("msg", ""),
            "error":   None if ok else reply.get("msg", "Auger command failed"),
            "x":       reply.get("x"),
            "y":       reply.get("y"),
        }, status=200 if ok else 409)

    except Exception as e:
        print(f"[ERROR] auger_control: {e}")
        return JsonResponse({"success": False, "error": str(e)}, status=500)
