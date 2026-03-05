"""
Ollama Sidecar — FastAPI service chạy bên trong Ollama container.
Expose:
  GET /api/system-info  → RAM, GPU, Disk (snapshot)
  GET /api/metrics      → CPU %, RAM %, Network I/O (real-time, cho chart)
Port: 11435
"""
import subprocess
import time
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="Ollama Sidecar", version="1.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

# ── Network baseline (để tính delta bytes/s) ──────────────────────────────────
_net_prev = {"bytes_recv": 0, "bytes_sent": 0, "ts": 0.0}


def _read_net_stats() -> dict:
    """Read /proc/net/dev, sum all interfaces except lo."""
    try:
        with open("/proc/net/dev") as f:
            lines = f.readlines()
        recv_total = sent_total = 0
        for line in lines[2:]:          # skip header rows
            parts = line.split()
            iface = parts[0].rstrip(":")
            if iface == "lo":
                continue
            recv_total += int(parts[1])
            sent_total += int(parts[9])
        return {"bytes_recv": recv_total, "bytes_sent": sent_total}
    except Exception:
        return {"bytes_recv": 0, "bytes_sent": 0}


def _get_ram() -> dict | None:
    try:
        with open("/proc/meminfo") as f:
            content = f.read()
        mem = {}
        for line in content.strip().split("\n"):
            parts = line.split()
            if len(parts) >= 2:
                mem[parts[0].rstrip(":")] = int(parts[1])
        total_kb = mem.get("MemTotal", 0)
        avail_kb = mem.get("MemAvailable", 0)
        if total_kb == 0:
            return None
        total_gb  = total_kb / (1024 * 1024)
        avail_gb  = avail_kb / (1024 * 1024)
        used_gb   = total_gb - avail_gb
        return {
            "total_gb":     round(total_gb, 1),
            "available_gb": round(avail_gb, 1),
            "used_gb":      round(used_gb, 1),
            "usage_pct":    round(used_gb / total_gb * 100) if total_gb > 0 else 0,
        }
    except Exception:
        return None


def _get_cpu_pct() -> float | None:
    """
    Compute CPU usage % by reading /proc/stat twice with a 200 ms gap.
    Returns a float 0-100 or None on error.
    """
    def _read_stat():
        with open("/proc/stat") as f:
            line = f.readline()          # first line: cpu ...
        vals = list(map(int, line.split()[1:]))
        idle    = vals[3]
        iowait  = vals[4] if len(vals) > 4 else 0
        total   = sum(vals)
        return total, idle + iowait

    try:
        t1, i1 = _read_stat()
        time.sleep(0.2)
        t2, i2 = _read_stat()
        delta_total = t2 - t1
        delta_idle  = i2 - i1
        if delta_total == 0:
            return 0.0
        return round((1 - delta_idle / delta_total) * 100, 1)
    except Exception:
        return None


def _get_gpu() -> dict | None:
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.free,memory.used,utilization.gpu,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        parts = [p.strip() for p in result.stdout.strip().split(",")]
        if len(parts) < 4:
            return None
        name     = parts[0]
        total_mb = int(parts[1])
        free_mb  = int(parts[2])
        used_mb  = int(parts[3])
        gpu_util = int(parts[4]) if len(parts) > 4 and parts[4] not in ("", "[N/A]") else None
        temp     = int(parts[5]) if len(parts) > 5 and parts[5] not in ("", "[N/A]") else None
        return {
            "name":                 name,
            "total_gb":             round(total_mb / 1024, 1),
            "free_gb":              round(free_mb  / 1024, 1),
            "used_gb":              round(used_mb  / 1024, 1),
            "usage_pct":            round(used_mb / total_mb * 100) if total_mb > 0 else 0,
            "gpu_utilization_pct":  gpu_util,
            "temperature_c":        temp,
        }
    except FileNotFoundError:
        return None
    except Exception:
        return None


def _get_disk() -> dict | None:
    try:
        r = subprocess.run(["df", "-h", "/root/.ollama"], capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            return None
        lines = r.stdout.strip().split("\n")
        if len(lines) < 2:
            return None
        parts = lines[1].split()
        if len(parts) < 5:
            return None
        rb = subprocess.run(["df", "-B1", "/root/.ollama"], capture_output=True, text=True, timeout=5)
        size_gb = used_b_gb = free_b_gb = None
        if rb.returncode == 0:
            blines = rb.stdout.strip().split("\n")
            if len(blines) >= 2:
                bp = blines[1].split()
                if len(bp) >= 4:
                    size_gb   = round(int(bp[1]) / (1024 ** 3), 1)
                    used_b_gb = round(int(bp[2]) / (1024 ** 3), 1)
                    free_b_gb = round(int(bp[3]) / (1024 ** 3), 1)
        return {
            "total":     parts[1],
            "used":      parts[2],
            "free":      parts[3],
            "usage_pct": parts[4].rstrip("%"),
            "total_gb":  size_gb,
            "used_gb":   used_b_gb,
            "free_gb":   free_b_gb,
        }
    except Exception:
        return None


# ── Endpoints ─────────────────────────────────────────────────────────────────

@app.get("/api/system-info")
def system_info():
    """Snapshot: RAM, GPU, Disk."""
    return {"ram": _get_ram(), "gpu": _get_gpu(), "disk": _get_disk()}


@app.get("/api/metrics")
def metrics():
    """
    Real-time metrics for dashboard charts:
      - cpu_pct        : CPU usage 0-100
      - ram_pct        : RAM usage 0-100
      - ram_used_gb    : RAM used GB
      - net_recv_kbps  : Network receive KB/s since last call
      - net_sent_kbps  : Network send KB/s since last call
      - gpu_pct        : GPU utilization 0-100 (null if no GPU)
      - gpu_vram_pct   : GPU VRAM usage 0-100 (null if no GPU)
      - ts             : Unix timestamp (ms)
    """
    global _net_prev

    now       = time.time()
    net_now   = _read_net_stats()
    delta_t   = now - _net_prev["ts"] if _net_prev["ts"] else 1.0
    delta_t   = max(delta_t, 0.001)

    recv_kbps = round((net_now["bytes_recv"] - _net_prev["bytes_recv"]) / delta_t / 1024, 1)
    sent_kbps = round((net_now["bytes_sent"] - _net_prev["bytes_sent"]) / delta_t / 1024, 1)

    # clamp negatives (counter reset on restart)
    recv_kbps = max(recv_kbps, 0)
    sent_kbps = max(sent_kbps, 0)

    _net_prev = {**net_now, "ts": now}

    ram  = _get_ram()
    gpu  = _get_gpu()
    cpu  = _get_cpu_pct()

    return {
        "ts":           int(now * 1000),
        "cpu_pct":      cpu,
        "ram_pct":      ram["usage_pct"] if ram else None,
        "ram_used_gb":  ram["used_gb"]   if ram else None,
        "net_recv_kbps": recv_kbps,
        "net_sent_kbps": sent_kbps,
        "gpu_pct":      gpu["gpu_utilization_pct"] if gpu else None,
        "gpu_vram_pct": gpu["usage_pct"]           if gpu else None,
    }


@app.get("/health")
def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=11435)