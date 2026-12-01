#!/usr/bin/env python3
"""
multiwan-fetch: download one file over every internet connection at once
------------------------------------------------------------------------
- Automatically discovers all active network interfaces (Wi-Fi, USB tethering, Ethernet).
- Queries Content-Length and Accept-Ranges from any HTTP/HTTPS URL.
- Splits remaining file bytes into chunks and downloads them in parallel across ALL interfaces.
- Merges throughput into a single combined high-speed pipeline.
- Resumes existing partial downloads without data loss.
- Live telemetry displaying per-interface speeds, aggregate speed, and ETA.
"""

import os
import sys
import time
import json
import argparse
import subprocess
import threading
from pathlib import Path
from typing import Dict, List, Optional, Tuple

CHUNK_SIZE = 8 * 1024 * 1024  # 8 MB chunks


def get_default_route_interfaces() -> set:
    """Interfaces that have an IPv4 default route, i.e. can reach the internet."""
    try:
        res = subprocess.run(["ip", "-j", "-4", "route", "show", "default"], capture_output=True, text=True, check=False)
        return {r.get("dev") for r in json.loads(res.stdout or "[]") if r.get("dev")}
    except Exception:
        return set()


def get_active_interfaces() -> List[str]:
    """Finds usable network interfaces: up, with an IPv4 address and a default route."""
    interfaces = []
    routed = get_default_route_interfaces()
    try:
        res = subprocess.run(["ip", "-j", "-br", "addr"], capture_output=True, text=True, check=False)
        data = json.loads(res.stdout) if res.stdout else []
        for item in data:
            ifname = item.get("ifname", "")
            operstate = item.get("operstate", "")
            if ifname == "lo" or operstate == "DOWN" or (routed and ifname not in routed):
                continue
            for addr in item.get("addr_info", []):
                local = addr.get("local", "")
                if "." in local:
                    interfaces.append(ifname)
                    break
    except Exception:
        pass
    return list(dict.fromkeys(interfaces))


def get_interface_ips() -> Dict[str, str]:
    """Returns mapping of interface -> IPv4 address."""
    mapping = {}
    try:
        res = subprocess.run(["ip", "-j", "-br", "addr"], capture_output=True, text=True, check=False)
        data = json.loads(res.stdout) if res.stdout else []
        for item in data:
            ifname = item.get("ifname", "")
            for addr in item.get("addr_info", []):
                local = addr.get("local", "")
                if "." in local:
                    mapping[ifname] = local
                    break
    except Exception:
        pass
    return mapping


def probe_url(url: str, cookies: str = "", user_agent: str = "") -> Tuple[str, int, bool]:
    """Resolves redirects, returns (final_url, content_length, supports_ranges)."""
    cmd = [
        "curl", "-4", "-sIL",
        "-o", "/dev/null",
        "-w", "%{url_effective}\\n%{http_code}\\n%{size_download}\\n",
    ]
    if cookies:
        cmd.extend(["-H", f"Cookie: {cookies}"])
    if user_agent:
        cmd.extend(["-H", f"User-Agent: {user_agent}"])
    cmd.append(url)

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    lines = res.stdout.strip().splitlines()
    final_url = lines[0] if lines else url

    # Probe headers directly
    hcmd = ["curl", "-4", "-sIL"]
    if cookies:
        hcmd.extend(["-H", f"Cookie: {cookies}"])
    if user_agent:
        hcmd.extend(["-H", f"User-Agent: {user_agent}"])
    hcmd.append(final_url)
    hres = subprocess.run(hcmd, capture_output=True, text=True, check=False)

    content_length = 0
    supports_ranges = False

    for line in hres.stdout.splitlines():
        lower = line.lower()
        if lower.startswith("content-length:"):
            try:
                content_length = int(line.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif lower.startswith("accept-ranges:") and "bytes" in lower:
            supports_ranges = True

    return final_url, content_length, supports_ranges


class SpeedTracker:
    def __init__(self, interfaces: List[str]):
        self.lock = threading.Lock()
        self.bytes_by_iface = {iface: 0 for iface in interfaces}
        self.total_downloaded = 0
        self.last_time = time.time()
        self.rates_by_iface = {iface: 0.0 for iface in interfaces}
        self.total_rate = 0.0

    def add_bytes(self, iface: str, count: int):
        with self.lock:
            if iface not in self.bytes_by_iface:
                self.bytes_by_iface[iface] = 0
                self.rates_by_iface[iface] = 0.0
            self.bytes_by_iface[iface] += count
            self.total_downloaded += count

    def update_rates(self):
        with self.lock:
            now = time.time()
            elapsed = now - self.last_time
            if elapsed >= 1.0:
                self.total_rate = self.total_downloaded / elapsed
                self.total_downloaded = 0
                for iface in list(self.bytes_by_iface.keys()):
                    self.rates_by_iface[iface] = self.bytes_by_iface[iface] / elapsed
                    self.bytes_by_iface[iface] = 0
                self.last_time = now


def download_chunk_curl(url: str, iface: str, start: int, end: int, cookies: str = "", user_agent: str = "") -> Optional[bytes]:
    """Downloads a chunk using curl bound to a specific network interface."""
    cmd = [
        "curl",
        "-4",
        "-f",
        "--interface", iface,
        "-H", f"Range: bytes={start}-{end}",
        "-s",
        "--retry", "3",
        "--retry-connrefused",
        "--connect-timeout", "10",
        "-m", "60",
    ]
    if cookies:
        cmd.extend(["-H", f"Cookie: {cookies}"])
    if user_agent:
        cmd.extend(["-H", f"User-Agent: {user_agent}"])
    else:
        cmd.extend(["-H", "User-Agent: multiwan-fetch/1.0 (+https://github.com/meet-the-1337/multiwan-fetch)"])

    cmd.append(url)
    try:
        res = subprocess.run(cmd, capture_output=True, check=True)
        if len(res.stdout) == (end - start + 1):
            return res.stdout
    except Exception:
        pass
    return None


def turbo_download(
    url: str,
    output_path: Path,
    workers_per_iface: int = 4,
    cookies: str = "",
    user_agent: str = ""
):
    print("=" * 70)
    print(" 🚀 MULTIWAN-FETCH — parallel download across all your connections")
    print("=" * 70)

    # 1. Probe URL
    print(f"🔍 Probing URL: {url[:80]}...")
    final_url, total_bytes, supports_ranges = probe_url(url, cookies, user_agent)
    print(f"🔗 Target: {final_url[:80]}")
    print(f"📏 Content-Length: {total_bytes / (1024**2):.2f} MB ({total_bytes} bytes)")
    print(f"⚡ Byte Ranges Supported: {'Yes' if supports_ranges else 'No (Single stream fallback)'}")

    output_path = Path(output_path).resolve()
    part_path = Path(str(output_path) + ".turbo_part")
    state_path = Path(str(output_path) + ".turbo_state.json")

    # 2. Detect Interfaces
    interfaces = get_active_interfaces()
    if not interfaces:
        sys.exit("No network interface with an internet route was found.")
    ip_map = get_interface_ips()
    iface_desc = [f"{iface} ({ip_map.get(iface, 'no-ip')})" for iface in interfaces]
    print(f"🌐 Active Interfaces: {', '.join(iface_desc)}")

    if not supports_ranges or total_bytes <= 0:
        print("⚠️ Server does not support chunk ranges or unknown size. Downloading via single stream...")
        if subprocess.run(["curl", "-f", "-L", "-o", str(output_path), url]).returncode != 0:
            sys.exit("Download failed (curl reported an error, e.g. HTTP error or invalid TLS certificate).")
        print(f"✅ Saved to: {output_path}")
        return

    # Check existing part file
    initial_size = 0
    if part_path.exists():
        initial_size = part_path.stat().st_size
    else:
        # Pre-allocate sparse file
        part_path.parent.mkdir(parents=True, exist_ok=True)
        with open(part_path, "wb") as f:
            f.truncate(total_bytes)

    # Load state
    completed_chunks = set()
    if state_path.exists():
        try:
            with open(state_path, "r") as f:
                data = json.load(f)
                completed_chunks = set(data.get("completed", []))
        except Exception:
            pass

    # Build chunk list
    all_chunks = []
    offset = 0
    chunk_id = 0
    while offset < total_bytes:
        end = min(offset + CHUNK_SIZE - 1, total_bytes - 1)
        if chunk_id not in completed_chunks:
            all_chunks.append((chunk_id, offset, end))
        offset = end + 1
        chunk_id += 1

    remaining_chunks = len(all_chunks)
    total_chunks = chunk_id
    done_bytes = len(completed_chunks) * CHUNK_SIZE
    done_bytes = min(done_bytes, total_bytes)

    print(f"📊 Total Chunks: {total_chunks} | Done: {len(completed_chunks)} | Remaining: {remaining_chunks}")
    if remaining_chunks == 0:
        print("🎉 Download already complete! Renaming...")
        part_path.rename(output_path)
        if state_path.exists():
            state_path.unlink()
        print(f"✅ Saved to: {output_path}")
        return

    total_workers = len(interfaces) * workers_per_iface
    print(f"⚡ Launching {total_workers} parallel streams ({workers_per_iface} streams per interface)")
    print("=" * 70)

    tracker = SpeedTracker(interfaces)
    file_lock = threading.Lock()
    state_lock = threading.Lock()
    running = True

    fp = open(part_path, "r+b")

    def save_state():
        with state_lock:
            try:
                with open(state_path, "w") as sf:
                    json.dump({"completed": list(completed_chunks)}, sf)
            except Exception:
                pass

    def telemetry():
        nonlocal done_bytes
        while running:
            time.sleep(1.0)
            tracker.update_rates()
            total_mb_s = tracker.total_rate / (1024 * 1024)
            pct = (done_bytes / total_bytes) * 100 if total_bytes > 0 else 0
            curr_mb = done_bytes / (1024**2)
            tot_mb = total_bytes / (1024**2)

            rem_bytes = max(0, total_bytes - done_bytes)
            eta_str = "--:--"
            if total_mb_s > 0.05:
                eta_sec = int(rem_bytes / (tracker.total_rate or 1))
                m, s = divmod(eta_sec, 60)
                h, m = divmod(m, 60)
                eta_str = f"{h}h {m}m" if h > 0 else f"{m}m {s}s"

            iface_stats = " | ".join(
                f"{iface}: {tracker.rates_by_iface.get(iface, 0.0) / (1024*1024):.2f} MB/s"
                for iface in interfaces
            )
            sys.stdout.write(
                f"\r[{curr_mb:.1f}/{tot_mb:.1f} MB - {pct:5.1f}%] ⚡ TOTAL: {total_mb_s:5.2f} MB/s ({iface_stats}) | ETA: {eta_str}   "
            )
            sys.stdout.flush()

    t_thread = threading.Thread(target=telemetry, daemon=True)
    t_thread.start()

    chunk_queue = list(all_chunks)
    queue_lock = threading.Lock()
    MAX_ATTEMPTS = 8
    attempts: Dict[int, int] = {}

    def worker_loop(iface: str):
        nonlocal done_bytes
        while True:
            with queue_lock:
                if not chunk_queue:
                    break
                cid, start, end = chunk_queue.pop(0)

            chunk_len = end - start + 1
            data = download_chunk_curl(final_url, iface, start, end, cookies, user_agent)

            if data and len(data) == chunk_len:
                with file_lock:
                    fp.seek(start)
                    fp.write(data)
                    fp.flush()
                with state_lock:
                    completed_chunks.add(cid)
                tracker.add_bytes(iface, chunk_len)
                with state_lock:
                    done_bytes += chunk_len
                if len(completed_chunks) % 10 == 0:
                    save_state()
            else:
                with queue_lock:
                    attempts[cid] = attempts.get(cid, 0) + 1
                    if attempts[cid] < MAX_ATTEMPTS:
                        chunk_queue.append((cid, start, end))
                time.sleep(1.0)

    threads = []
    for iface in interfaces:
        for _ in range(workers_per_iface):
            t = threading.Thread(target=worker_loop, args=(iface,))
            t.daemon = True
            t.start()
            threads.append(t)

    for t in threads:
        t.join()

    running = False
    fp.close()
    save_state()

    print("\n" + "=" * 70)
    if len(completed_chunks) == total_chunks:
        part_path.rename(output_path)
        if state_path.exists():
            state_path.unlink()
        print(f"🎉 Download successfully completed!")
        print(f"📁 Destination: {output_path}")
    else:
        print(f"⚠️ Incomplete: {len(completed_chunks)}/{total_chunks} chunks. Re-run to resume.")


def main():
    parser = argparse.ArgumentParser(description="Download one file over every internet connection at once.")
    parser.add_argument("url", help="Download URL")
    parser.add_argument("-o", "--output", help="Output file path", default=None)
    parser.add_argument("-w", "--workers", type=int, default=4, help="Workers per interface (default: 4)")
    parser.add_argument("-c", "--cookies", default="", help="Cookie string")
    parser.add_argument("-u", "--user-agent", default="", help="Custom User-Agent")

    args = parser.parse_args()

    if not args.output:
        filename = args.url.split("?")[0].rstrip("/").split("/")[-1]
        if not filename or "." not in filename:
            filename = "downloaded_file"
        output_path = Path.home() / "Downloads" / filename
    else:
        output_path = Path(args.output)

    turbo_download(args.url, output_path, args.workers, args.cookies, args.user_agent)


if __name__ == "__main__":
    main()
