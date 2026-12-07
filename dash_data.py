"""
dash_data.py -- background sampler for the SerialDeck dashboard.

Everything runs in worker threads and lands in a shared snapshot dict, so the
render loop never blocks on nvidia-smi / process enumeration.

Data sources
------------
psutil        cpu / per-core / freq / ram / swap / disk / net / boot time
nvidia-smi    gpu util, temp, vram, power, clock  (no extra dependency)
winreg        cpu model string
"""
from __future__ import annotations

import collections
import ctypes
import platform
import subprocess
import threading
import time
import winreg

import psutil

HISTORY = 150          # sparkline samples (1 Hz)


def cpu_model() -> str:
    try:
        with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            return winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
    except Exception:
        return platform.processor() or "CPU"


def _run(cmd: list[str], timeout: float = 2.0) -> str:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           creationflags=0x08000000)   # CREATE_NO_WINDOW
        return p.stdout.strip()
    except Exception:
        return ""


class Sampler:
    """One background thread per data source, one shared snapshot."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.snap: dict = {
            "cpu": {}, "gpu": {}, "mem": {}, "disk": {}, "net": {},
            "sys": {}, "hist": {},
        }
        self._stop = threading.Event()
        self._proc_cpu_primed = False
        self._prev_disk = psutil.disk_io_counters()
        self._prev_net = psutil.net_io_counters()
        self._prev_t = time.time()
        self._hist = {k: collections.deque(maxlen=HISTORY)
                      for k in ("cpu", "gpu", "net_rx", "net_tx", "mem", "disk_r", "disk_w")}
        self.cpu_name = cpu_model()
        self.gpu_name = ""
        self.host = platform.node()
        self._threads: list[threading.Thread] = []

    # -- lifecycle ---------------------------------------------------
    def start(self) -> "Sampler":
        psutil.cpu_percent(percpu=True)          # prime the counters
        self._spawn(self._loop_fast, 1.0)
        self._spawn(self._loop_gpu, 1.0)
        self._spawn(self._loop_slow, 5.0)
        return self

    def stop(self) -> None:
        self._stop.set()

    def _spawn(self, fn, period: float) -> None:
        def run():
            while not self._stop.is_set():
                t0 = time.perf_counter()
                try:
                    fn()
                except Exception:
                    pass
                self._stop.wait(max(0.05, period - (time.perf_counter() - t0)))
        th = threading.Thread(target=run, daemon=True)
        th.start()
        self._threads.append(th)

    # -- collectors --------------------------------------------------
    def _loop_fast(self) -> None:
        now = time.time()
        dt = max(1e-3, now - self._prev_t)
        self._prev_t = now

        per = psutil.cpu_percent(percpu=True)
        total = sum(per) / len(per) if per else 0.0
        freq = psutil.cpu_freq()

        vm = psutil.virtual_memory()
        sm = psutil.swap_memory()

        d = psutil.disk_io_counters()
        n = psutil.net_io_counters()
        d_read = (d.read_bytes - self._prev_disk.read_bytes) / dt if d else 0
        d_write = (d.write_bytes - self._prev_disk.write_bytes) / dt if d else 0
        n_rx = (n.bytes_recv - self._prev_net.bytes_recv) / dt if n else 0
        n_tx = (n.bytes_sent - self._prev_net.bytes_sent) / dt if n else 0
        self._prev_disk, self._prev_net = d, n

        with self.lock:
            self.snap["cpu"] = {
                "total": total,
                "per": per,
                "freq": freq.current if freq else 0.0,
                "freq_max": freq.max if freq and freq.max else 0.0,
                "cores": len(per),
                "model": self.cpu_name,
            }
            self.snap["mem"] = {
                "used": vm.used, "total": vm.total, "percent": vm.percent,
                "avail": vm.available,
                "swap_used": sm.used, "swap_total": sm.total,
                "swap_pct": sm.percent,
            }
            self.snap["disk"] = {**self.snap.get("disk", {}),
                                 "read": d_read, "write": d_write}
            self.snap["net"] = {
                **self.snap.get("net", {}),
                "rx": n_rx, "tx": n_tx,
                "rx_total": n.bytes_recv if n else 0,
                "tx_total": n.bytes_sent if n else 0,
            }
            self._hist["cpu"].append(total)
            self._hist["mem"].append(vm.percent)
            self._hist["net_rx"].append(n_rx)
            self._hist["net_tx"].append(n_tx)
            self._hist["disk_r"].append(d_read)
            self._hist["disk_w"].append(d_write)
            print(f"[fast] total={total:.0f}% per={len(per)}", flush=True) if False else None
            self.snap["hist"] = {k: list(v) for k, v in self._hist.items()}

    def _loop_gpu(self) -> None:
        out = _run(["nvidia-smi",
                    "--query-gpu=name,utilization.gpu,temperature.gpu,"
                    "memory.used,memory.total,power.draw,power.limit,"
                    "clocks.sm,clocks.max.sm",
                    "--format=csv,noheader,nounits"])
        gpu = {"ok": False}
        if out:
            parts = [p.strip() for p in out.splitlines()[0].split(",")]
            if len(parts) >= 9:
                def f(x):
                    try:
                        return float(x)
                    except ValueError:
                        return 0.0
                gpu = {
                    "ok": True,
                    "name": parts[0],
                    "util": f(parts[1]),
                    "temp": f(parts[2]),
                    "vram_used": f(parts[3]),
                    "vram_total": f(parts[4]),
                    "power": f(parts[5]),
                    "power_limit": f(parts[6]),
                    "clock": f(parts[7]),
                    "clock_max": f(parts[8]),
                }
                self.gpu_name = parts[0]
        with self.lock:
            self.snap["gpu"] = gpu
            self._hist["gpu"].append(gpu.get("util", 0.0) if gpu.get("ok") else 0.0)
            self.snap["hist"] = {k: list(v) for k, v in self._hist.items()}

    def _loop_slow(self) -> None:
        parts = []
        for p in psutil.disk_partitions(all=False):
            if "cdrom" in (p.opts or "") or not p.fstype:
                continue
            try:
                u = psutil.disk_usage(p.mountpoint)
            except Exception:
                continue
            parts.append({"letter": p.device.rstrip("\\"),
                          "label": p.fstype,
                          "used": u.used, "total": u.total, "pct": u.percent})
        parts.sort(key=lambda x: x["letter"])

        procs = len(psutil.pids())
        top_name, top_cpu = "-", 0.0
        ncores = psutil.cpu_count(logical=True) or 1
        tops: list[tuple[int, str]] = []
        tops_cpu: list[tuple[float, str]] = []
        if not self._proc_cpu_primed:
            # 首轮采样前建一次 CPU% 基线，否则进程榜全是 0
            try:
                for _p in psutil.process_iter(["name", "cpu_percent"]):
                    pass
            except Exception:
                pass
            time.sleep(0.25)
            self._proc_cpu_primed = True
        for p in psutil.process_iter(["name", "cpu_percent", "memory_info"]):
            try:
                nm = (p.info["name"] or "?").lower()
                if nm in ("system idle process", "idle", "system"):
                    continue
                c = (p.info["cpu_percent"] or 0.0) / ncores   # % of whole machine
                if c > top_cpu:
                    top_cpu, top_name = c, p.info["name"] or "?"
                if c > 0:
                    tops_cpu.append((c, p.info["name"] or "?"))
                rss = p.info.get("memory_info").rss if p.info.get("memory_info") else 0
                if rss:
                    tops.append((rss, p.info["name"] or "?"))
            except Exception:
                continue
        tops.sort(reverse=True)
        tops_cpu.sort(reverse=True)
        top_mem = [(n.replace(".exe", ""), r / 2**20) for r, n in tops[:4]]
        top_cpu_list = [(n.replace(".exe", ""), c) for c, n in tops_cpu[:4]]

        try:
            link = max((st.speed for st in psutil.net_if_stats().values()
                        if st.isup and st.speed and st.speed > 0), default=0)
        except Exception:
            link = 0

        boot = psutil.boot_time()
        try:
            import ctypes
            u = ctypes.windll.user32
            res = f"{u.GetSystemMetrics(0)}×{u.GetSystemMetrics(1)}"
        except Exception:
            res = "-"
        try:
            ver = platform.version().split(".")[-1]
            osname = "Windows 11" if int(ver) >= 22000 else f"{platform.system()} {platform.release()}"
        except Exception:
            osname = "-"
        with self.lock:
            self.snap["disk"]["volumes"] = parts
            self.snap["net"] = {**self.snap.get("net", {}), "link": link}
            self.snap["sys"] = {
                "procs": procs,
                "uptime": time.time() - boot,
                "boot": boot,
                "res": res,
                "os": osname,
                "top_name": (top_name or "-").replace(".exe", ""),
                "top_cpu": top_cpu,
                "top_cpu_list": top_cpu_list,
                "top_mem": top_mem,
                "host": self.host,
            }
            try:
                addrs = psutil.net_if_addrs()
                lan = []
                for name, alist in addrs.items():
                    if name.lower().startswith(("loopback", "本地连接*")):
                        continue
                    for a in alist:
                        if a.family == 2 and not a.address.startswith("169.254"):
                            lan.append((name, a.address))
                self.snap["sys"]["lan"] = lan[:3]
            except Exception:
                self.snap["sys"]["lan"] = []

    # -- access ------------------------------------------------------
    def get(self) -> dict:
        with self.lock:
            return dict(self.snap)


# ---------------------------------------------------------------- helpers
def human(n: float, base: float = 1024.0) -> str:
    if n < 0:
        return "0"
    for unit in ("B", "K", "M", "G", "T"):
        if n < base or unit == "T":
            return f"{n:.0f}{unit}" if unit in "BKT" else f"{n:.1f}{unit}"
        n /= base
    return f"{n:.1f}P"


def human_speed(n: float) -> str:
    """bytes/s -> '1.2M/s'"""
    return human(n) + "/s"


def uptime_str(sec: float) -> str:
    d, rem = divmod(int(sec), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}天{h:02d}:{m:02d}"
    return f"{h:02d}:{m:02d}"


if __name__ == "__main__":
    s = Sampler().start()
    time.sleep(2.5)
    import json
    print(json.dumps(s.get(), indent=1, ensure_ascii=False, default=str)[:3000])
    s.stop()

