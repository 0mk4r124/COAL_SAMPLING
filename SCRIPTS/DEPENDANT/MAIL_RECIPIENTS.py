"""
SCRIPTS/DEPENDANT/MAIL_RECIPIENTS.py
 
Single place that decides WHO gets WHICH mail and WHETHER a mail class is sent
at all. Added on top of the existing ALERT_RECIPIENTS setup - nothing that
already worked changes shape.
 
Lists
-----
  ALERT_RECIPIENTS    the internal / engineering list. Unchanged, still the
                      base list for every mail exactly as before.
  CLIENT_RECIPIENTS   NEW. The client-side list. Appended to EVERY mail the
                      system sends, on top of ALERT_RECIPIENTS.
 
Both are comma separated:
  ALERT_RECIPIENTS  = "eng1@company.com,eng2@company.com"
  CLIENT_RECIPIENTS = "client1@client.com,client2@client.com"
 
Per-mail extra lists (optional - leave unset and the mail just goes to
ALERT + CLIENT):
  MAIL_TO_NEW_VEHICLE
  MAIL_TO_VENDOR_MISMATCH
  MAIL_TO_INSPECTION_DONE
  MAIL_TO_CYCLE_BLOCKED
  MAIL_TO_CYCLE_COMPLETE
  MAIL_TO_TRAINING_SYNC
  MAIL_TO_SCHEDULED_REPORT
 
On/off switches ("1/0", "true/false", "yes/no"):
  MAIL_NEW_VEHICLE_ENABLED       default 0   <- new-vehicle mail is now OFF
  MAIL_VENDOR_MISMATCH_ENABLED   default 1
  MAIL_INSPECTION_DONE_ENABLED   default 1
  MAIL_CYCLE_BLOCKED_ENABLED     default 1
  MAIL_CYCLE_COMPLETE_ENABLED    default 1
  MAIL_TRAINING_SYNC_ENABLED     default 1
  MAIL_SCHEDULED_REPORT_ENABLED  default 1
 
Env is read on EVERY call (cheap dict lookups), not cached at import, so a
value corrected in .env takes effect on the next service restart without any
import-order surprises.
"""
 
import os
import logging
 
logger = logging.getLogger(__name__)
 
 
# =====================================================================
# MAIL KINDS
# =====================================================================
 
KIND_NEW_VEHICLE      = "new_vehicle"        # RFID not in VEHICLE_MASTER
KIND_VENDOR_MISMATCH  = "vendor_mismatch"    # same number, different vendor
KIND_INSPECTION_DONE  = "inspection_done"    # vehicle inspected successfully
KIND_CYCLE_BLOCKED    = "cycle_blocked"      # AI obstruction / hard material
KIND_CYCLE_COMPLETE   = "cycle_complete"     # end-of-cycle + raw training data
KIND_TRAINING_SYNC    = "training_sync"      # TRAINING_SYNC folder mail
KIND_SCHEDULED_REPORT = "scheduled_report"   # SCHEDULED_JOBS daily/weekly
KIND_GENERIC          = "generic"            # anything not classified
 
# kind -> (extra-recipient env var, enable env var, default enabled)
_KIND_CONFIG = {
    KIND_NEW_VEHICLE:      ("MAIL_TO_NEW_VEHICLE",      "MAIL_NEW_VEHICLE_ENABLED",      False),
    KIND_VENDOR_MISMATCH:  ("MAIL_TO_VENDOR_MISMATCH",  "MAIL_VENDOR_MISMATCH_ENABLED",  True),
    KIND_INSPECTION_DONE:  ("MAIL_TO_INSPECTION_DONE",  "MAIL_INSPECTION_DONE_ENABLED",  True),
    KIND_CYCLE_BLOCKED:    ("MAIL_TO_CYCLE_BLOCKED",    "MAIL_CYCLE_BLOCKED_ENABLED",    True),
    KIND_CYCLE_COMPLETE:   ("MAIL_TO_CYCLE_COMPLETE",   "MAIL_CYCLE_COMPLETE_ENABLED",   True),
    KIND_TRAINING_SYNC:    ("MAIL_TO_TRAINING_SYNC",    "MAIL_TRAINING_SYNC_ENABLED",    True),
    KIND_SCHEDULED_REPORT: ("MAIL_TO_SCHEDULED_REPORT", "MAIL_SCHEDULED_REPORT_ENABLED", True),
    KIND_GENERIC:          ("",                          "",                              True),
}
 
 
# =====================================================================
# HELPERS
# =====================================================================
 
def _split(raw: str | None) -> list[str]:
    """'a@x.com, b@y.com' -> ['a@x.com', 'b@y.com']. Empty-safe."""
    if not raw:
        return []
    return [r.strip() for r in str(raw).replace(";", ",").split(",") if r.strip()]
 
 
def _dedupe(addresses: list[str]) -> list[str]:
    """Keep order, drop case-insensitive duplicates and obvious non-addresses."""
    seen = set()
    out = []
    for a in addresses:
        if "@" not in a:
            logger.warning(f"[MAIL-TO] Ignoring malformed recipient: {a!r}")
            continue
        key = a.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(a)
    return out
 
 
def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "y", "on")
 
 
# =====================================================================
# PUBLIC API
# =====================================================================
 
def alert_recipients() -> list[str]:
    """The internal / engineering list (ALERT_RECIPIENTS). Unchanged."""
    return _dedupe(_split(os.getenv("ALERT_RECIPIENTS")))
 
 
def client_recipients() -> list[str]:
    """The NEW client list (CLIENT_RECIPIENTS)."""
    return _dedupe(_split(os.getenv("CLIENT_RECIPIENTS")))
 
 
def recipients_for(kind: str = KIND_GENERIC) -> list[str]:
    """
    Full 'To' list for one mail kind:
        ALERT_RECIPIENTS + CLIENT_RECIPIENTS + MAIL_TO_<KIND>
 
    Unknown kinds fall back to ALERT + CLIENT, so a new caller can never end
    up mailing nobody by using a typo'd kind.
    """
    extra_var, _enable_var, _default = _KIND_CONFIG.get(kind, _KIND_CONFIG[KIND_GENERIC])
    combined = alert_recipients() + client_recipients()
    if extra_var:
        combined += _split(os.getenv(extra_var))
    return _dedupe(combined)
 
 
def is_enabled(kind: str = KIND_GENERIC) -> bool:
    """
    Is this class of mail switched on? Only the new-vehicle mail defaults to
    OFF - it was turned off deliberately, not disabled by a missing env var.
    """
    extra_var, enable_var, default = _KIND_CONFIG.get(kind, _KIND_CONFIG[KIND_GENERIC])
    if not enable_var:
        return True
    return _flag(enable_var, default)
 
 
def describe() -> str:
    """One-line summary for the startup log - addresses are not secrets here,
    but the count is enough to spot an empty list without printing everyone."""
    return (f"alert={len(alert_recipients())} client={len(client_recipients())} "
            + " ".join(
                f"{k}={'on' if is_enabled(k) else 'OFF'}"
                for k in (KIND_NEW_VEHICLE, KIND_VENDOR_MISMATCH, KIND_INSPECTION_DONE,
                          KIND_CYCLE_BLOCKED, KIND_CYCLE_COMPLETE)
            ))