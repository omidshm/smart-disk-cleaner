"""Physical disk health & SMART diagnostics (zero-admin NVMe SMART + Windows Storage + Admin ATA SMART)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from core.catalog import get_volume_info


def is_windows_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _read_nvme_temperature_props(handle: int) -> dict[str, int]:
    """Query StorageDeviceTemperatureProperty (51) for current/warning/critical thresholds."""
    class Q(ctypes.Structure):
        _fields_ = [("PropertyId", wt.DWORD), ("QueryType", wt.DWORD), ("AdditionalParameters", ctypes.c_byte * 1)]

    class TEMP_INFO(ctypes.Structure):
        _fields_ = [
            ("Index", wt.USHORT),
            ("Temperature", wt.SHORT),
            ("OverThreshold", wt.SHORT),
            ("UnderThreshold", wt.SHORT),
            ("OverCharged", wt.BOOLEAN),
            ("Reserved", ctypes.c_byte * 3),
        ]

    class TEMP_DESC(ctypes.Structure):
        _fields_ = [
            ("Version", wt.DWORD),
            ("Size", wt.DWORD),
            ("Critical", wt.SHORT),
            ("Warning", wt.SHORT),
            ("InfoCount", wt.USHORT),
            ("Reserved0", ctypes.c_byte * 2),
            ("Reserved1", wt.DWORD * 2),
            ("TemperatureInfo", TEMP_INFO * 4),
        ]

    q = Q(51, 0)
    desc = TEMP_DESC()
    br = wt.DWORD()
    ok = ctypes.windll.kernel32.DeviceIoControl(
        handle, 0x002D1400, ctypes.byref(q), ctypes.sizeof(q),
        ctypes.byref(desc), ctypes.sizeof(desc), ctypes.byref(br), None,
    )
    if not ok:
        return {}
    out: dict[str, int] = {}
    if desc.InfoCount >= 1 and -40 < desc.TemperatureInfo[0].Temperature < 150:
        out["temperature_c"] = int(desc.TemperatureInfo[0].Temperature)
    if 0 < desc.Warning < 150:
        out["temp_warning_c"] = int(desc.Warning)
    if 0 < desc.Critical < 150:
        out["temp_critical_c"] = int(desc.Critical)
    return out


def read_nvme_smart(disk_index: int) -> dict[str, Any] | None:
    """Read NVMe Health Information Log Page 0x02 via IOCTL_STORAGE_QUERY_PROPERTY (works without Admin)."""
    if os.name != "nt":
        return None

    class STORAGE_PROTOCOL_SPECIFIC_DATA(ctypes.Structure):
        _fields_ = [
            ("ProtocolType", wt.DWORD),
            ("DataType", wt.DWORD),
            ("ProtocolDataRequestValue", wt.DWORD),
            ("ProtocolDataRequestSubValue", wt.DWORD),
            ("ProtocolDataOffset", wt.DWORD),
            ("ProtocolDataLength", wt.DWORD),
            ("FixedProtocolReturnData", wt.DWORD),
            ("ProtocolDataRequestSubValue2", wt.DWORD),
            ("ProtocolDataRequestSubValue3", wt.DWORD),
            ("Reserved", wt.DWORD),
        ]

    class QUERY_BUF(ctypes.Structure):
        _fields_ = [
            ("PropertyId", wt.DWORD),
            ("QueryType", wt.DWORD),
            ("ProtocolSpecific", STORAGE_PROTOCOL_SPECIFIC_DATA),
            ("Data", ctypes.c_ubyte * 512),
        ]

    handle = ctypes.windll.kernel32.CreateFileW(f"\\\\.\\PhysicalDrive{disk_index}", 0, 3, None, 3, 0, None)
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    if handle == INVALID_HANDLE_VALUE or handle == 0:
        return None
    try:
        temp_props = _read_nvme_temperature_props(handle)
        buf = QUERY_BUF()
        buf.PropertyId = 49  # StorageDeviceProtocolSpecificProperty
        buf.QueryType = 0
        buf.ProtocolSpecific.ProtocolType = 3  # ProtocolTypeNvme
        buf.ProtocolSpecific.DataType = 2      # NVMeDataTypeLogPage
        buf.ProtocolSpecific.ProtocolDataRequestValue = 2  # Health Info Log Page 0x02
        buf.ProtocolSpecific.ProtocolDataOffset = ctypes.sizeof(STORAGE_PROTOCOL_SPECIFIC_DATA)
        buf.ProtocolSpecific.ProtocolDataLength = 512
        br = wt.DWORD()
        ok = ctypes.windll.kernel32.DeviceIoControl(
            handle, 0x002D1400, ctypes.byref(buf), ctypes.sizeof(buf),
            ctypes.byref(buf), ctypes.sizeof(buf), ctypes.byref(br), None,
        )
        if not ok:
            return temp_props or None

        raw = bytes(buf.Data)
        crit_warn = int(raw[0])
        temp_k = int.from_bytes(raw[1:3], "little")
        avail_spare = int(raw[3])
        spare_thresh = int(raw[4])
        pct_used = int(raw[5])
        read_bytes = int.from_bytes(raw[32:48], "little") * 512000
        written_bytes = int.from_bytes(raw[48:64], "little") * 512000
        power_cycles = int.from_bytes(raw[112:128], "little")
        power_on_hours = int.from_bytes(raw[128:144], "little")
        unsafe_shutdowns = int.from_bytes(raw[144:160], "little")
        media_errors = int.from_bytes(raw[160:176], "little")
        err_log_entries = int.from_bytes(raw[176:192], "little")

        result: dict[str, Any] = {
            "smart_source": "nvme_ioctl",
            "critical_warning": crit_warn,
            "temperature_c": (temp_k - 273) if 200 < temp_k < 450 else temp_props.get("temperature_c"),
            "temp_warning_c": temp_props.get("temp_warning_c"),
            "temp_critical_c": temp_props.get("temp_critical_c"),
            "available_spare_pct": avail_spare,
            "available_spare_threshold_pct": spare_thresh,
            "percentage_used": pct_used,
            "remaining_life_pct": max(0, 100 - pct_used),
            "data_read_bytes": read_bytes,
            "data_written_bytes": written_bytes,
            "power_cycles": power_cycles,
            "power_on_hours": power_on_hours,
            "unsafe_shutdowns": unsafe_shutdowns,
            "media_errors": media_errors,
            "error_log_entries": err_log_entries,
        }
        return result
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def read_ata_smart(disk_index: int) -> dict[str, Any] | None:
    """Read ATA SMART attributes via SMART_RCV_DRIVE_DATA (requires Administrator privileges)."""
    if os.name != "nt":
        return None

    class IDEREGS(ctypes.Structure):
        _fields_ = [
            ("bFeaturesReg", ctypes.c_ubyte),
            ("bSectorCountReg", ctypes.c_ubyte),
            ("bSectorNumberReg", ctypes.c_ubyte),
            ("bCylLowReg", ctypes.c_ubyte),
            ("bCylHighReg", ctypes.c_ubyte),
            ("bDriveHeadReg", ctypes.c_ubyte),
            ("bCommandReg", ctypes.c_ubyte),
            ("bReserved", ctypes.c_ubyte),
        ]

    class SENDCMDINPARAMS(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("cBufferSize", wt.DWORD),
            ("irDriveRegs", IDEREGS),
            ("bDriveNumber", ctypes.c_ubyte),
            ("bReserved", ctypes.c_ubyte * 3),
            ("dwReserved", wt.DWORD * 4),
            ("bBuffer", ctypes.c_ubyte * 1),
        ]

    class DRIVERSTATUS(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("bDriverError", ctypes.c_ubyte),
            ("bIDEError", ctypes.c_ubyte),
            ("bReserved", ctypes.c_ubyte * 2),
            ("dwReserved", wt.DWORD * 2),
        ]

    class SENDCMDOUTPARAMS(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("cBufferSize", wt.DWORD),
            ("DriverStatus", DRIVERSTATUS),
            ("bBuffer", ctypes.c_ubyte * 512),
        ]

    handle = ctypes.windll.kernel32.CreateFileW(f"\\\\.\\PhysicalDrive{disk_index}", 0xC0000000, 3, None, 3, 0, None)
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    if handle == INVALID_HANDLE_VALUE or handle == 0:
        return None
    try:
        inp = SENDCMDINPARAMS()
        inp.cBufferSize = 512
        inp.irDriveRegs.bFeaturesReg = 0xD0
        inp.irDriveRegs.bSectorCountReg = 1
        inp.irDriveRegs.bSectorNumberReg = 1
        inp.irDriveRegs.bCylLowReg = 0x4F
        inp.irDriveRegs.bCylHighReg = 0xC2
        inp.irDriveRegs.bDriveHeadReg = 0xA0
        inp.irDriveRegs.bCommandReg = 0xB0
        out = SENDCMDOUTPARAMS()
        br = wt.DWORD()
        ok = ctypes.windll.kernel32.DeviceIoControl(
            handle, 0x0007C088, ctypes.byref(inp), ctypes.sizeof(inp) - 1,
            ctypes.byref(out), ctypes.sizeof(out), ctypes.byref(br), None,
        )
        if not ok:
            return None

        buf = bytes(out.bBuffer)
        # Attribute table starts at byte 2, 30 entries x 12 bytes each
        attrs: dict[int, tuple[int, int]] = {}
        for i in range(30):
            off = 2 + i * 12
            attr_id = buf[off]
            if attr_id == 0:
                continue
            cur_val = buf[off + 3]
            raw_val = int.from_bytes(buf[off + 5: off + 11], "little")
            attrs[attr_id] = (cur_val, raw_val)

        res: dict[str, Any] = {"smart_source": "ata_smart"}
        if 194 in attrs or 190 in attrs:
            raw_t = (attrs.get(194) or attrs.get(190))[1]
            t_c = raw_t & 0xFF
            if 5 <= t_c <= 110:
                res["temperature_c"] = t_c
        if 9 in attrs:
            res["power_on_hours"] = attrs[9][1] & 0xFFFFFFFF
        if 12 in attrs:
            res["power_cycles"] = attrs[12][1] & 0xFFFFFFFF
        if 5 in attrs:
            res["reallocated_sectors"] = attrs[5][1] & 0xFFFFFFFF
        if 196 in attrs:
            res["reallocation_events"] = attrs[196][1] & 0xFFFFFFFF
        if 197 in attrs:
            res["pending_sectors"] = attrs[197][1] & 0xFFFFFFFF
        if 198 in attrs:
            res["uncorrectable_sectors"] = attrs[198][1] & 0xFFFFFFFF
        if 199 in attrs:
            res["udma_crc_errors"] = attrs[199][1] & 0xFFFFFFFF
        # Some SATA SSDs expose wear/remaining life at 231/233/177
        for life_id in (231, 202):
            if life_id in attrs and 0 <= attrs[life_id][0] <= 100:
                res["remaining_life_pct"] = attrs[life_id][0]
                break
        return res
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _query_windows_storage_disks() -> list[dict[str, Any]]:
    if os.name != "nt":
        return []
    ps_script = (
        "Get-PhysicalDisk | ForEach-Object { "
        "$rc = $_ | Get-StorageReliabilityCounter -ErrorAction SilentlyContinue; "
        "[PSCustomObject]@{ "
        "DeviceId = $_.DeviceId; FriendlyName = $_.FriendlyName; SerialNumber = $_.SerialNumber; "
        "FirmwareVersion = $_.FirmwareVersion; MediaType = $_.MediaType; BusType = $_.BusType; "
        "HealthStatus = $_.HealthStatus; OperationalStatus = ($_.OperationalStatus -join ', '); "
        "Size = $_.Size; "
        "RcTemp = if ($rc) { $rc.Temperature } else { $null }; "
        "RcTempMax = if ($rc) { $rc.TemperatureMax } else { $null }; "
        "RcWear = if ($rc) { $rc.Wear } else { $null }; "
        "RcPoh = if ($rc) { $rc.PowerOnHours } else { $null }; "
        "RcReadErr = if ($rc) { $rc.ReadErrorsUncorrected } else { $null }; "
        "RcWriteErr = if ($rc) { $rc.WriteErrorsUncorrected } else { $null }; "
        "RcCycles = if ($rc) { $rc.StartStopCycleCount } else { $null }; "
        "} } | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True, text=True, timeout=8,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        raw = json.loads(proc.stdout)
        return raw if isinstance(raw, list) else [raw]
    except Exception:
        return []


def collect_disk_diagnostics() -> dict[str, Any]:
    """Collect combined physical disk health, NVMe/ATA SMART telemetry, and partition space status."""
    admin = is_windows_admin()
    phys_rows = _query_windows_storage_disks()

    # Map mounted partitions to physical disk index
    partitions_by_disk: dict[int, list[dict[str, Any]]] = {}
    if os.name == "nt":
        import string
        for letter in string.ascii_uppercase:
            root = Path(f"{letter}:\\")
            if not root.exists():
                continue
            try:
                v = get_volume_info(root)
                if v.physical_disk is not None:
                    partitions_by_disk.setdefault(v.physical_disk, []).append({
                        "letter": f"{letter}:",
                        "label": v.label,
                        "total_bytes": v.total_bytes,
                        "free_bytes": v.free_bytes,
                        "low_space": v.free_bytes < 20 * 1024**3,
                    })
            except OSError:
                pass

    disks_out: list[dict[str, Any]] = []
    for row in phys_rows:
        try:
            did = int(row.get("DeviceId"))
        except (TypeError, ValueError):
            continue

        model = str(row.get("FriendlyName") or f"PhysicalDrive{did}").strip()
        bus_type = str(row.get("BusType") or "").strip()
        raw_media = str(row.get("MediaType") or "").strip()
        if raw_media in ("SSD", "HDD"):
            media_type = raw_media
        elif bus_type.upper() == "NVME" or any(tok in model.lower() for tok in ("ssd", "nvme", "solid state")):
            media_type = "SSD"
        else:
            media_type = "HDD"

        health_status = str(row.get("HealthStatus") or "Unknown")
        op_status = str(row.get("OperationalStatus") or "Unknown")

        smart: dict[str, Any] = {}
        if bus_type.upper() == "NVME":
            smart = read_nvme_smart(did) or {}
        if not smart:
            smart = read_ata_smart(did) or {}

        # Merge StorageReliabilityCounter values if present
        if row.get("RcTemp") is not None and smart.get("temperature_c") is None:
            smart["temperature_c"] = int(row["RcTemp"])
        if row.get("RcTempMax") is not None and smart.get("temp_critical_c") is None:
            smart["temp_critical_c"] = int(row["RcTempMax"])
        if row.get("RcWear") is not None and smart.get("remaining_life_pct") is None:
            wear_val = int(row["RcWear"])
            smart["percentage_used"] = wear_val
            smart["remaining_life_pct"] = max(0, 100 - wear_val)
        if row.get("RcPoh") is not None and smart.get("power_on_hours") is None:
            smart["power_on_hours"] = int(row["RcPoh"])
        if row.get("RcCycles") is not None and smart.get("power_cycles") is None:
            smart["power_cycles"] = int(row["RcCycles"])
        if row.get("RcReadErr") is not None:
            smart["read_errors"] = int(row["RcReadErr"])
        if row.get("RcWriteErr") is not None:
            smart["write_errors"] = int(row["RcWriteErr"])

        # Compute warnings & severity
        warnings: list[str] = []
        severity = "ok"  # ok | warn | danger

        if health_status.lower() not in ("healthy", "ok"):
            warnings.append(f"Windows HealthStatus: {health_status}")
            severity = "danger" if health_status.lower() == "unhealthy" else "warn"

        crit_warn = int(smart.get("critical_warning") or 0)
        if crit_warn:
            warnings.append(f"NVMe Critical Warning flag (0x{crit_warn:02x})")
            severity = "danger"

        rem_life = smart.get("remaining_life_pct")
        if rem_life is not None:
            if rem_life <= 10:
                warnings.append(f"SSD remaining life critically low ({rem_life}%)")
                severity = "danger"
            elif rem_life <= 25:
                warnings.append(f"SSD wear notice ({rem_life}% remaining)")
                if severity == "ok":
                    severity = "warn"

        spare = smart.get("available_spare_pct")
        spare_thr = smart.get("available_spare_threshold_pct")
        if spare is not None and spare_thr is not None and spare <= spare_thr:
            warnings.append(f"Available spare ({spare}%) at/below threshold ({spare_thr}%)")
            severity = "danger"

        temp_c = smart.get("temperature_c")
        temp_warn = smart.get("temp_warning_c") or 65
        if temp_c is not None and temp_c >= temp_warn:
            warnings.append(f"High drive temperature ({temp_c}°C)")
            if severity == "ok":
                severity = "warn"

        for err_key, label in (
            ("media_errors", "Media errors"),
            ("reallocated_sectors", "Reallocated sectors"),
            ("pending_sectors", "Pending sectors"),
            ("uncorrectable_sectors", "Uncorrectable sectors"),
            ("read_errors", "Uncorrected read errors"),
            ("write_errors", "Uncorrected write errors"),
        ):
            val = int(smart.get(err_key) or 0)
            if val > 0:
                warnings.append(f"{label}: {val}")
                severity = "danger"

        parts = partitions_by_disk.get(did, [])
        low_parts = [p["letter"] for p in parts if p["low_space"]]
        if low_parts:
            warnings.append(f"Low free space (<20 GB) on {', '.join(low_parts)}")
            if severity == "ok":
                severity = "warn"

        disks_out.append({
            "device_id": did,
            "model": model,
            "serial_number": str(row.get("SerialNumber") or "").strip(),
            "firmware": str(row.get("FirmwareVersion") or "").strip(),
            "media_type": media_type,
            "bus_type": bus_type,
            "size_bytes": int(row.get("Size") or 0),
            "health_status": health_status,
            "operational_status": op_status,
            "severity": severity,
            "warnings": warnings,
            "partitions": parts,
            "smart": smart,
            "smart_available": bool(smart),
        })

    disks_out.sort(key=lambda d: (0 if d["media_type"] == "SSD" else 1, d["device_id"]))

    return {
        "is_admin": admin,
        "collected_at": time.time(),
        "total_disks": len(disks_out),
        "ssd_count": sum(1 for d in disks_out if d["media_type"] == "SSD"),
        "hdd_count": sum(1 for d in disks_out if d["media_type"] == "HDD"),
        "warning_count": sum(1 for d in disks_out if d["severity"] != "ok"),
        "disks": disks_out,
    }
