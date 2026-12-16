#!/usr/bin/env python3
"""
MAD MINER BTC v15.0 — PSYCHIE Continuous Microhash Siphon
================================================

Standard-library-only reference implementation.

Modules
-------
* Bitcoin SHA-256d Stratum V1 client (real pool shares; no consensus changes)
* Delta-66 market analytics (66 hourly returns; heuristic 24h scenario, not advice)
* Serpent HEX audit fingerprint (SHA-256 integrity tag; NOT the Serpent cipher)
* Continuous application-telemetry siphon with BLAKE2s microhashes and chained integrity records
* JSONL audit trail and terminal dashboard
* Paper mode by default; live pool mining requires an explicit --mode live

IMPORTANT
---------
CPU SHA-256d mining is generally not competitive on Bitcoin mainnet. This program
does not promise earnings, block discovery, prediction accuracy, or profitability.
Delta-66 and Serpent HEX are analytics/audit modules only. They never alter Bitcoin
headers, hashes, targets, shares, or consensus rules.

Python 3.9+. No third-party packages required.
"""

import argparse
import hashlib
import json
import math
import multiprocessing as mp
import os
import queue
import signal
import socket
import shutil
import subprocess
import ssl
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

VERSION = "18.0.0-ANDROID-ADAPTIVE-PSYCHIE"
DEFAULT_HOST = "stratum.braiins.com"
DEFAULT_PORT = 3443
DEFAULT_USER = "YOUR_ACCOUNT.YOUR_WORKER"
DEFAULT_AUDIT = "mad_miner_audit.jsonl"
DEFAULT_MEMORY = "mad_miner_psychie_memory.jsonl"
DEFAULT_LEARNING = "mad_miner_psychie_learning.jsonl"
DEFAULT_MICROHASH = "mad_miner_microhashes.jsonl"
BINANCE_KLINES = "https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=1h&limit=100"
DIFF1_TARGET = int(
    "00000000ffff0000000000000000000000000000000000000000000000000000", 16
)
MAX_TARGET = (1 << 256) - 1


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def sha256d(data):
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


def serpent_hex_fingerprint(record):
    """Audit fingerprint only; this is not Serpent encryption or a PoW algorithm."""
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(b"MAD-MINER|SERPENT-HEX-AUDIT|V1|" + canonical).hexdigest().upper()


def microhash(data):
    """Compact 128-bit BLAKE2s fingerprint for one canonical telemetry record."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("microhash input must be bytes-like")
    return hashlib.blake2s(bytes(data), digest_size=16, person=b"MADV15").hexdigest()


class MicrohashSiphon:
    """Asynchronously fingerprints allowlisted MAD MINER application events.

    It does not sniff packets, inspect unrelated processes, or collect keystrokes.
    Raw event contents remain in the separate audit log; this stream stores compact
    fingerprints and metadata so the audit record can be checked later.
    """

    _STOP = object()

    def __init__(self, path, queue_size=4096):
        self.path = Path(path)
        self.queue = queue.Queue(maxsize=max(16, int(queue_size)))
        self.previous_chain = bytes(32)
        self.sequence = 0
        self.dropped = 0
        self.errors = 0
        self.lock = threading.Lock()
        self.closed = False
        self.thread = threading.Thread(target=self._run, name="microhash-siphon", daemon=True)
        self.thread.start()

    def submit(self, record):
        if self.closed:
            return False
        # Canonical bytes are queued, not arbitrary external input.
        payload = json.dumps(record, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False).encode("utf-8")
        try:
            self.queue.put_nowait((record.get("timestamp", utc_now()),
                                   str(record.get("event", "unknown")),
                                   record.get("serpent_hex"), payload))
            return True
        except queue.Full:
            with self.lock:
                self.dropped += 1
            return False

    def _run(self):
        while True:
            item = self.queue.get()
            try:
                if item is self._STOP:
                    return
                timestamp, event, audit_fingerprint, payload = item
                digest = bytes.fromhex(microhash(payload))
                self.sequence += 1
                chain_material = (self.previous_chain + self.sequence.to_bytes(8, "big") + digest)
                chain = hashlib.blake2s(chain_material, digest_size=32,
                                        person=b"MADCHAIN").digest()
                row = {
                    "timestamp": timestamp,
                    "sequence": self.sequence,
                    "source": "mad_miner_application_telemetry",
                    "event": event,
                    "payload_bytes": len(payload),
                    "audit_fingerprint": audit_fingerprint,
                    "microhash_blake2s_128": digest.hex(),
                    "previous_chain": self.previous_chain.hex(),
                    "chain_hash_blake2s_256": chain.hex(),
                }
                line = json.dumps(row, sort_keys=True, separators=(",", ":"))
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
                self.previous_chain = chain
            except (OSError, ValueError, TypeError):
                with self.lock:
                    self.errors += 1
            finally:
                self.queue.task_done()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.queue.put(self._STOP)
        self.queue.join()
        self.thread.join(timeout=5)

    def status(self):
        with self.lock:
            return {"queued": self.queue.qsize(), "dropped": self.dropped,
                    "write_errors": self.errors, "sequence_written": self.sequence}


def verify_microhash_log(path):
    """Verify sequence continuity and the BLAKE2s chained fingerprints."""
    previous = bytes(32)
    expected_sequence = 1
    checked = 0
    try:
        with Path(path).open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                row = json.loads(line)
                if int(row.get("sequence", -1)) != expected_sequence:
                    return {"passed": False, "checked": checked,
                            "error": "sequence mismatch", "line": line_number}
                if row.get("previous_chain") != previous.hex():
                    return {"passed": False, "checked": checked,
                            "error": "previous-chain mismatch", "line": line_number}
                digest_hex = row.get("microhash_blake2s_128", "")
                digest = bytes.fromhex(digest_hex)
                if len(digest) != 16:
                    return {"passed": False, "checked": checked,
                            "error": "invalid microhash length", "line": line_number}
                material = previous + expected_sequence.to_bytes(8, "big") + digest
                chain = hashlib.blake2s(material, digest_size=32,
                                        person=b"MADCHAIN").digest()
                if row.get("chain_hash_blake2s_256") != chain.hex():
                    return {"passed": False, "checked": checked,
                            "error": "chain fingerprint mismatch", "line": line_number}
                previous = chain
                expected_sequence += 1
                checked += 1
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return {"passed": False, "checked": checked, "error": str(exc)}
    return {"passed": True, "checked": checked,
            "final_chain_hash": previous.hex()}


class AuditLog:
    def __init__(self, path, microhash_path=DEFAULT_MICROHASH):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.previous = "0" * 64
        self.siphon = MicrohashSiphon(microhash_path) if microhash_path else None

    def write(self, event, **fields):
        record = {"timestamp": utc_now(), "event": event, **fields}
        record["previous"] = self.previous
        record["serpent_hex"] = serpent_hex_fingerprint(record)
        line = json.dumps(record, sort_keys=True, separators=(",", ":"))
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
            self.previous = hashlib.sha256(line.encode()).hexdigest()
        if self.siphon:
            self.siphon.submit(record)
        return record

    def close(self):
        if self.siphon:
            self.siphon.close()


def target_for_difficulty(value):
    try:
        difficulty = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("invalid pool difficulty")
    if not difficulty.is_finite() or difficulty <= 0:
        raise ValueError("pool difficulty must be positive")
    numerator, denominator = difficulty.as_integer_ratio()
    return max(1, min(MAX_TARGET, (DIFF1_TARGET * denominator) // numerator))


def swap_words(data):
    if len(data) % 4:
        raise ValueError("word-swapped field must be a multiple of four bytes")
    return b"".join(data[i:i + 4][::-1] for i in range(0, len(data), 4))


def build_header(job, extranonce1, extranonce2):
    job_id, prevhash, coinb1, coinb2, branches, version, nbits, ntime, clean = job
    coinbase = bytes.fromhex(coinb1) + extranonce1 + extranonce2 + bytes.fromhex(coinb2)
    merkle_root = sha256d(coinbase)
    for branch in branches:
        merkle_root = sha256d(merkle_root + bytes.fromhex(branch))
    previous_hash = swap_words(bytes.fromhex(prevhash))
    return (
        struct.pack("<I", int(version, 16))
        + previous_hash
        + merkle_root
        + struct.pack("<I", int(ntime, 16))
        + struct.pack("<I", int(nbits, 16))
    )


def hash_worker(worker_id, header_prefix, target, job_id, extranonce2_hex,
                ntime, worker_name, stop_event, result_queue, nonce_start,
                worker_count):
    nonce = nonce_start
    hashes = 0
    while not stop_event.is_set() and nonce <= 0xFFFFFFFF:
        header = header_prefix + struct.pack("<I", nonce)
        digest = sha256d(header)
        hashes += 1
        if int.from_bytes(digest, "little") <= target:
            result_queue.put(("share", worker_name, job_id, extranonce2_hex,
                              ntime, f"{nonce:08x}", digest.hex()))
        if hashes >= 8192:
            result_queue.put(("rate", worker_id, hashes))
            hashes = 0
        nonce += worker_count
    if hashes:
        result_queue.put(("rate", worker_id, hashes))


class Delta66:
    """Transparent heuristic using the latest 66 hourly close-to-close returns."""

    def __init__(self, audit, timeout=12):
        self.audit = audit
        self.timeout = timeout
        self.last = None

    def ingest(self):
        request = urllib.request.Request(
            BINANCE_KLINES,
            headers={"User-Agent": "MAD-MINER/3.0", "Accept": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            rows = json.loads(response.read().decode("utf-8"))
        closes = [float(row[4]) for row in rows if len(row) > 4]
        if len(closes) < 67 or any((not math.isfinite(x) or x <= 0) for x in closes):
            raise ValueError("market feed did not provide 67 valid hourly closes")
        returns = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
        window = returns[-66:]
        mean = sum(window) / len(window)
        variance = sum((x - mean) ** 2 for x in window) / len(window)
        volatility = math.sqrt(variance)
        momentum_24h = sum(window[-24:])
        # A deliberately conservative, clipped trend extrapolation.
        predicted_return = max(-0.10, min(0.10, momentum_24h * 0.25))
        current = closes[-1]
        forecast = current * math.exp(predicted_return)
        confidence = max(0.0, min(100.0, 100.0 / (1.0 + volatility * 500.0)))
        result = {
            "source": "Binance public BTCUSDT hourly klines",
            "observed_at": utc_now(),
            "spot_usd": round(current, 2),
            "forecast_24h_usd_heuristic": round(forecast, 2),
            "forecast_change_pct_heuristic": round((math.exp(predicted_return) - 1) * 100, 3),
            "volatility_hourly_pct": round(volatility * 100, 4),
            "confidence_score_heuristic": round(confidence, 1),
            "feature_count": 66,
            "model": "clipped 25%-weighted 24h log-momentum baseline",
            "disclaimer": "Experimental heuristic; not a calibrated forecast or financial advice.",
        }
        self.last = result
        self.audit.write("delta66_market_snapshot", **result)
        return result


class AdaptiveMiningAgent:
    """Chooses a conservative worker count at each fresh pool job boundary.

    It uses OS load average where available and a user-defined CPU budget.
    It never changes Bitcoin work, targets, headers, or share validation.
    """

    def __init__(self, max_workers, cpu_budget=75.0, enabled=True):
        self.max_workers = max(1, int(max_workers))
        self.cpu_budget = max(10.0, min(100.0, float(cpu_budget)))
        self.enabled = bool(enabled)
        self.last_decision = None

    def choose(self):
        cores = max(1, os.cpu_count() or 1)
        ceiling = min(self.max_workers, cores, 32)
        if not self.enabled:
            decision = {"workers": ceiling, "reason": "adaptive control disabled"}
        else:
            try:
                load1 = float(os.getloadavg()[0])
                if not math.isfinite(load1) or load1 < 0:
                    raise ValueError("invalid system load average")
                budget_capacity = max(1, int(math.floor(cores * self.cpu_budget / 100.0)))
                external_load = max(0.0, load1)
                available = max(1, int(math.floor(budget_capacity - external_load)))
                selected = min(ceiling, available)
                decision = {
                    "workers": selected,
                    "reason": "OS load-average headroom estimate",
                    "cpu_cores": cores,
                    "load_average_1m": round(load1, 3),
                    "cpu_budget_pct": self.cpu_budget,
                    "budget_worker_capacity": budget_capacity,
                }
            except (AttributeError, OSError, TypeError, ValueError):
                selected = min(ceiling, max(1, int(math.floor(cores * self.cpu_budget / 100.0))))
                decision = {
                    "workers": selected,
                    "reason": "portable CPU-budget fallback; load average unavailable",
                    "cpu_cores": cores,
                    "cpu_budget_pct": self.cpu_budget,
                }
        self.last_decision = decision
        return decision



class ThermalMonitor:
    """Best-effort Linux thermal-zone reader; unavailable sensors are never guessed."""

    def __init__(self, warning_c=80.0, critical_c=85.0):
        self.warning_c = float(warning_c)
        self.critical_c = float(critical_c)

    def read_cpu_celsius(self):
        values = []
        for path in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
            try:
                raw = float(path.read_text(encoding="ascii").strip())
                # Linux thermal sysfs commonly reports millidegrees Celsius.
                value = raw / 1000.0 if raw > 1000 else raw
                if -20.0 <= value <= 150.0:
                    values.append(value)
            except (OSError, ValueError):
                continue
        return max(values) if values else None

    def status(self):
        temp = self.read_cpu_celsius()
        if temp is None:
            return {"available": False, "temperature_c": None,
                    "status": "unavailable", "worker_cap": None}
        if temp >= self.critical_c:
            return {"available": True, "temperature_c": round(temp, 1),
                    "status": "critical", "worker_cap": 1}
        if temp >= self.warning_c:
            return {"available": True, "temperature_c": round(temp, 1),
                    "status": "hot", "worker_cap": 1}
        return {"available": True, "temperature_c": round(temp, 1),
                "status": "normal", "worker_cap": None}


class LearningStore:
    """Append-only measured hashrate observations grouped by worker count."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def add(self, workers, hashrate, temperature_c=None):
        if workers < 1 or not math.isfinite(hashrate) or hashrate <= 0:
            return
        row = {"timestamp": utc_now(), "workers": int(workers),
               "hashrate_hs": round(float(hashrate), 3),
               "temperature_c": temperature_c}
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, sort_keys=True) + "\n")

    def summary(self, limit=500):
        if not self.path.exists():
            return {}
        try:
            with self.lock, self.path.open("r", encoding="utf-8") as handle:
                rows = handle.readlines()[-limit:]
        except OSError:
            return {}
        grouped = {}
        for line in rows:
            try:
                row = json.loads(line)
                workers = int(row["workers"])
                rate = float(row["hashrate_hs"])
                if workers > 0 and math.isfinite(rate) and rate > 0:
                    grouped.setdefault(workers, []).append(rate)
            except (ValueError, TypeError, KeyError, json.JSONDecodeError):
                continue
        return {count: {"samples": len(rates),
                        "mean_hashrate_hs": sum(rates) / len(rates),
                        "best_hashrate_hs": max(rates)}
                for count, rates in grouped.items() if rates}


class SelfLearningMiningController:
    """Learns from observed throughput; only selects worker count at job boundaries."""

    def __init__(self, max_workers, cpu_budget, learning_path,
                 thermal_warning=80.0, thermal_critical=85.0):
        self.max_workers = max(1, int(max_workers))
        self.cpu_budget = max(10.0, min(100.0, float(cpu_budget)))
        self.store = LearningStore(learning_path)
        self.thermal = ThermalMonitor(thermal_warning, thermal_critical)
        self.last_decision = None

    def observe(self, workers, hashrate):
        thermal = self.thermal.status()
        self.store.add(workers, hashrate, thermal.get("temperature_c"))

    def choose(self):
        cores = max(1, os.cpu_count() or 1)
        budget_cap = min(self.max_workers, cores, 32,
                         max(1, int(math.floor(cores * self.cpu_budget / 100.0))))
        thermal = self.thermal.status()
        cap = budget_cap
        if thermal["worker_cap"] is not None:
            cap = min(cap, thermal["worker_cap"])

        history = self.store.summary()
        candidates = list(range(1, cap + 1))
        if history:
            # Prefer measured mean throughput; modestly favor under-tested settings.
            def score(count):
                item = history.get(count)
                if not item:
                    return (float("inf"), 0)
                return (item["mean_hashrate_hs"], item["samples"])
            known = [n for n in candidates if n in history]
            unknown = [n for n in candidates if n not in history]
            if unknown:
                selected = min(unknown, key=lambda n: (history.get(n, {}).get("samples", 0), n))
                reason = "controlled exploration: collect a baseline for this worker count"
            elif known:
                selected = max(known, key=lambda n: (score(n)[0], -score(n)[1]))
                reason = "best measured average hashrate among safe worker counts"
            else:
                selected, reason = 1, "safe fallback"
        else:
            selected = cap
            reason = "initial baseline; no historical throughput observations"

        decision = {"workers": selected, "reason": reason,
                    "cpu_cores": cores, "cpu_budget_pct": self.cpu_budget,
                    "budget_worker_cap": budget_cap, "thermal": thermal,
                    "history_by_workers": history}
        self.last_decision = decision
        return decision


class StratumMiner:
    def __init__(self, args, audit):
        self.args = args
        self.audit = audit
        self.sock = None
        self.reader = None
        self.incoming = queue.Queue()
        self.send_lock = threading.Lock()
        self.next_id = 3
        self.pending = set()
        self.subscribed = False
        self.authorized = False
        self.extranonce1 = b""
        self.extranonce2_size = 0
        self.extranonce_counter = 0
        self.difficulty = None
        self.target = None
        self.job = None
        self.stop_event = None
        self.processes = []
        self.results = None
        self.hashes = 0
        self.accepted = 0
        self.rejected = 0
        self.started = time.monotonic()
        self.last_report = self.started
        self.learning_controller = SelfLearningMiningController(
            max_workers=args.workers,
            cpu_budget=args.cpu_budget,
            learning_path=args.learning,
            thermal_warning=args.thermal_warning,
            thermal_critical=args.thermal_critical,
        )
        self.active_workers = max(1, args.workers)
        self.last_rate_hashes = 0
        self.last_rate_time = self.started

    def send(self, obj):
        payload = (json.dumps(obj, separators=(",", ":")) + "\n").encode()
        with self.send_lock:
            self.sock.sendall(payload)

    def reader_loop(self):
        try:
            while True:
                line = self.reader.readline()
                if not line:
                    break
                try:
                    self.incoming.put(json.loads(line))
                except json.JSONDecodeError:
                    self.incoming.put({"_bad_line": line[:200]})
        except (OSError, ssl.SSLError, ValueError) as exc:
            self.incoming.put({"_reader_error": str(exc)})
        finally:
            self.incoming.put({"_closed": True})

    def connect(self):
        raw = socket.create_connection((self.args.host, self.args.port), timeout=20)
        context = ssl.create_default_context()
        self.sock = context.wrap_socket(raw, server_hostname=self.args.host)
        self.sock.settimeout(None)
        self.reader = self.sock.makefile("r", encoding="utf-8", newline="\n")
        threading.Thread(target=self.reader_loop, daemon=True).start()
        print(f"TLS connected: {self.args.host}:{self.args.port}")
        self.send({"id": 1, "method": "mining.subscribe", "params": ["MAD-MINER/" + VERSION]})
        self.send({"id": 2, "method": "mining.authorize",
                   "params": [self.args.user, self.args.password]})

    def stop_workers(self):
        if self.stop_event is not None:
            self.stop_event.set()
        for process in self.processes:
            process.join(timeout=0.5)
            if process.is_alive():
                process.terminate()
                process.join(timeout=0.5)
        self.processes = []
        self.stop_event = None

    def start_job(self):
        if not (self.subscribed and self.authorized and self.job and self.target):
            return
        self.stop_workers()
        try:
            job_id = self.job[0]
            ex2 = self.extranonce_counter.to_bytes(self.extranonce2_size, "big")
            self.extranonce_counter = (self.extranonce_counter + 1) % (1 << (8 * self.extranonce2_size))
            prefix = build_header(self.job, self.extranonce1, ex2)
        except (ValueError, OverflowError, struct.error) as exc:
            print("Cannot build pool job:", exc)
            self.audit.write("job_build_error", error=str(exc))
            return
        if len(prefix) != 76:
            raise ValueError(f"internal header prefix must be 76 bytes, got {len(prefix)}")
        self.stop_event = mp.Event()
        self.results = mp.Queue()
        if self.args.adaptive_workers:
            decision = self.learning_controller.choose()
            count = decision["workers"]
        else:
            thermal = self.learning_controller.thermal.status()
            count = self.args.workers
            if thermal["worker_cap"] is not None:
                count = min(count, thermal["worker_cap"])
            decision = {"workers": count, "reason": "fixed worker setting with thermal safety cap",
                        "thermal": thermal}
        self.active_workers = count
        for index in range(count):
            process = mp.Process(
                target=hash_worker,
                args=(index, prefix, self.target, job_id, ex2.hex(),
                      self.job[7], self.args.user, self.stop_event,
                      self.results, index, count),
                daemon=True,
            )
            process.start()
            self.processes.append(process)
        self.audit.write("mining_job_started", job_id=job_id,
                         pool_difficulty=str(self.difficulty), workers=count,
                         adaptive_decision=decision)
        print(f"Mining job {job_id} | difficulty {self.difficulty} | workers {count} "
              f"| PSYCHIE: {decision['reason']}")

    def handle_message(self, msg):
        if "_reader_error" in msg:
            raise ConnectionError(msg["_reader_error"])
        if "_closed" in msg:
            raise ConnectionError("pool closed the connection")
        if "_bad_line" in msg:
            print("Warning: ignored malformed pool message")
            return
        mid = msg.get("id")
        if mid == 1:
            if msg.get("error") or not msg.get("result"):
                raise ConnectionError("Stratum subscribe failed: " + str(msg.get("error")))
            result = msg["result"]
            if not isinstance(result, list) or len(result) < 3:
                raise ConnectionError("unexpected subscribe response")
            self.extranonce1 = bytes.fromhex(result[1])
            self.extranonce2_size = int(result[2])
            if not 1 <= self.extranonce2_size <= 8:
                raise ConnectionError("unsupported extranonce2 size")
            self.subscribed = True
            if self.job:
                self.start_job()
            return
        if mid == 2:
            if msg.get("error") or msg.get("result") is not True:
                raise ConnectionError("worker authorization failed: " + str(msg.get("error")))
            self.authorized = True
            print("Authorized worker:", self.args.user)
            if self.job:
                self.start_job()
            return
        if mid in self.pending:
            self.pending.discard(mid)
            if msg.get("result") is True and not msg.get("error"):
                self.accepted += 1
                self.audit.write("share_accepted", total=self.accepted)
                print("\nAccepted share:", self.accepted)
            else:
                self.rejected += 1
                self.audit.write("share_rejected", total=self.rejected, error=msg.get("error"))
                print("\nRejected share:", self.rejected, msg.get("error"))
            return
        method = msg.get("method")
        params = msg.get("params") or []
        if method == "mining.set_difficulty":
            if not params:
                return
            self.difficulty = params[0]
            self.target = target_for_difficulty(self.difficulty)
            if self.job:
                self.start_job()
        elif method == "mining.notify":
            if len(params) < 9:
                print("Ignoring incomplete mining.notify")
                return
            self.job = tuple(params[:9])
            # Every notify supersedes the previous work; clean_jobs is respected.
            self.start_job()
        elif method == "mining.set_extranonce":
            if len(params) >= 2:
                self.extranonce1 = bytes.fromhex(params[0])
                self.extranonce2_size = int(params[1])
                if not 1 <= self.extranonce2_size <= 8:
                    raise ConnectionError("unsupported extranonce2 size")
                self.start_job()
        elif method == "client.reconnect":
            raise ConnectionError("pool requested reconnect")

    def drain_results(self):
        if self.results is None:
            return
        while True:
            try:
                item = self.results.get_nowait()
            except queue.Empty:
                break
            if item[0] == "rate":
                self.hashes += item[2]
            elif item[0] == "share":
                _, worker, job_id, ex2, ntime, nonce, digest = item
                if self.job and job_id == self.job[0]:
                    request_id = self.next_id
                    self.next_id += 1
                    self.pending.add(request_id)
                    self.send({"id": request_id, "method": "mining.submit",
                               "params": [worker, job_id, ex2, ntime, nonce]})
                    self.audit.write("share_submitted", job_id=job_id,
                                     nonce=nonce, hash=digest)
                    print("\nShare submitted:", digest[:24] + "...")

    def run(self):
        self.connect()
        print("Worker:", self.args.user)
        print("Ctrl+C stops mining. Only pool-accepted shares are confirmed.")
        try:
            while True:
                self.drain_results()
                try:
                    self.handle_message(self.incoming.get(timeout=0.25))
                except queue.Empty:
                    pass
                now = time.monotonic()
                if now - self.last_report >= 5:
                    interval = max(now - self.last_rate_time, 0.001)
                    interval_hashes = max(0, self.hashes - self.last_rate_hashes)
                    rate = interval_hashes / interval
                    thermal = self.learning_controller.thermal.status()
                    if self.args.adaptive_workers:
                        self.learning_controller.observe(self.active_workers, rate)
                    self.audit.write(
                        "mining_telemetry",
                        hashrate_hs=round(rate, 3),
                        workers=self.active_workers,
                        accepted_shares=self.accepted,
                        rejected_shares=self.rejected,
                        cpu_temperature_c=thermal.get("temperature_c"),
                        thermal_status=thermal.get("status"),
                    )
                    temp_text = (f" | CPU: {thermal['temperature_c']:.1f}C"
                                 if thermal["temperature_c"] is not None else " | CPU: n/a")
                    print(f"\rHashrate: {rate:,.1f} H/s | workers: {self.active_workers}"
                          f" | accepted: {self.accepted} | rejected: {self.rejected}"
                          f"{temp_text}", end="", flush=True)
                    self.last_rate_hashes = self.hashes
                    self.last_rate_time = now
                    self.last_report = now
        finally:
            self.stop_workers()
            if self.sock:
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.sock.close()



# ---------------------------------------------------------------------------
# PSYCHIE intelligence layer — advisory only; never changes Bitcoin consensus.
# ---------------------------------------------------------------------------

class PersistentMemory:
    """Small append-only memory store for prior snapshots and agent decisions."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def remember(self, item):
        record = {"timestamp": utc_now(), **item}
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, sort_keys=True) + "\n")
        return record

    def recent(self, limit=20):
        if not self.path.exists():
            return []
        with self.lock:
            with self.path.open("r", encoding="utf-8") as handle:
                lines = handle.readlines()[-max(1, limit):]
        records = []
        for line in lines:
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return records


class EvidenceVerifier:
    """Checks provenance and numeric sanity before agents use a snapshot."""

    REQUIRED = ("source", "observed_at", "spot_usd",
                "forecast_24h_usd_heuristic", "feature_count")

    def verify(self, snapshot):
        missing = [key for key in self.REQUIRED if key not in snapshot]
        numeric_ok = all(
            isinstance(snapshot.get(key), (int, float))
            and math.isfinite(float(snapshot[key]))
            and float(snapshot[key]) > 0
            for key in ("spot_usd", "forecast_24h_usd_heuristic")
        )
        source_ok = snapshot.get("source") == "Binance public BTCUSDT hourly klines"
        checks = {
            "required_fields_present": not missing,
            "positive_finite_prices": numeric_ok,
            "known_source_label": source_ok,
            "expected_feature_window": snapshot.get("feature_count") == 66,
        }
        return {"passed": all(checks.values()), "checks": checks,
                "missing_fields": missing,
                "limitations": ["Source label is not cryptographic proof of origin.",
                                "A passing check does not validate forecast accuracy."]}


class ResearcherAgent:
    """Describes the data source and what was actually observed."""

    def run(self, snapshot):
        return {"agent": "researcher", "finding":
                "Snapshot uses Binance public BTCUSDT hourly candles.",
                "observed_at": snapshot.get("observed_at"),
                "window": snapshot.get("feature_count"),
                "source": snapshot.get("source")}


class AnalystAgent:
    """Interprets measured values without presenting heuristics as facts."""

    def run(self, snapshot):
        change = float(snapshot.get("forecast_change_pct_heuristic", 0.0))
        volatility = float(snapshot.get("volatility_hourly_pct", 0.0))
        if change > 0.25:
            direction = "positive momentum signal in the heuristic"
        elif change < -0.25:
            direction = "negative momentum signal in the heuristic"
        else:
            direction = "near-neutral momentum signal in the heuristic"
        return {"agent": "analyst", "momentum_assessment": direction,
                "heuristic_change_pct": change, "hourly_volatility_pct": volatility,
                "interpretation": "Descriptive analysis; not a trading signal."}


class ForecasterAgent:
    """Reports the existing Delta-66 scenario, without recalibrating it."""

    def run(self, snapshot):
        return {"agent": "forecaster",
                "scenario_usd": snapshot.get("forecast_24h_usd_heuristic"),
                "scenario_change_pct": snapshot.get("forecast_change_pct_heuristic"),
                "model": snapshot.get("model"),
                "confidence_score_heuristic": snapshot.get("confidence_score_heuristic"),
                "warning": "Experimental heuristic, not a calibrated forecast."}


class PlannerAgent:
    """Creates a human-reviewed operational plan; mining controller acts separately."""

    def run(self, snapshot, verification, worker_limit):
        plan = ["Keep paper mode as the default until pool settings are reviewed.",
                "Compare future snapshots with realized outcomes before trusting the heuristic.",
                "Review CPU temperature, power cost, and pool terms before any live run."]
        if not verification["passed"]:
            plan.insert(0, "HOLD: snapshot verification failed; do not use it for decisions.")
        else:
            plan.append(f"Worker ceiling detected by this host: {worker_limit}.")
            plan.append("Adaptive mining selects a conservative worker count at each new pool job when enabled.")
        return {"agent": "planner", "recommendations": plan,
                "automatic_changes": False}


class PsychieCoordinator:
    """Coordinates specialist agents and stores a compact, auditable memory."""

    def __init__(self, audit, memory_path=DEFAULT_MEMORY):
        self.audit = audit
        self.memory = PersistentMemory(memory_path)
        self.verifier = EvidenceVerifier()
        self.researcher = ResearcherAgent()
        self.analyst = AnalystAgent()
        self.forecaster = ForecasterAgent()
        self.planner = PlannerAgent()

    def run(self, snapshot, worker_limit=None):
        verification = self.verifier.verify(snapshot)
        report = {
            "system": "PSYCHIE / MAD MINER", "version": VERSION,
            "verification": verification,
            "agents": [self.researcher.run(snapshot)],
        }
        if verification["passed"]:
            report["agents"].extend([self.analyst.run(snapshot),
                                     self.forecaster.run(snapshot)])
        else:
            report["agents"].append({"agent": "analyst",
                                     "status": "withheld: evidence checks failed"})
        report["agents"].append(self.planner.run(
            snapshot, verification, worker_limit or (os.cpu_count() or 1)))
        memory_item = {"event": "psychie_cycle", "verification_passed": verification["passed"],
                       "spot_usd": snapshot.get("spot_usd"),
                       "forecast_usd": snapshot.get("forecast_24h_usd_heuristic"),
                       "forecast_change_pct": snapshot.get("forecast_change_pct_heuristic") }
        self.memory.remember(memory_item)
        self.audit.write("psychie_cycle", verification_passed=verification["passed"],
                         agents=[entry["agent"] for entry in report["agents"]])
        report["memory"] = {"stored": True,
                            "prior_records_available": max(0, len(self.memory.recent()) - 1)}
        report["safety"] = {"mining_rules_modified": False,
                            "live_mining_enabled": False,
                            "agent_actions_require_human_approval": True}
        return report


def self_test():
    assert hashlib.sha256(b"abc").hexdigest() == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    assert sha256d(b"").hex() == (
        "5df6e0e2761359d30a8275058e299fcc0381534545f55cf43e41983f5d4c9456"
    )
    assert target_for_difficulty(1) == DIFF1_TARGET
    assert target_for_difficulty(2) == DIFF1_TARGET // 2
    assert swap_words(bytes.fromhex("0001020304050607")) == bytes.fromhex("0302010007060504")
    job = ("job", "00" * 32, "00", "00", [], "20000000", "1d00ffff", "65000000", True)
    assert len(build_header(job, b"\x01\x02\x03\x04", b"\x00\x00\x00\x01")) == 76
    record = {"event": "test", "value": 66}
    assert serpent_hex_fingerprint(record) == serpent_hex_fingerprint(record)
    assert microhash(b"microhash-test") == microhash(b"microhash-test")
    assert len(microhash(b"microhash-test")) == 32  # 128-bit digest, hex encoded
    verifier = EvidenceVerifier()
    assert verifier.verify({"source": "Binance public BTCUSDT hourly klines",
        "observed_at": utc_now(), "spot_usd": 1.0,
        "forecast_24h_usd_heuristic": 1.0, "feature_count": 66})["passed"]
    assert not verifier.verify({})["passed"]
    adaptive = AdaptiveMiningAgent(max_workers=2, cpu_budget=75, enabled=False)
    assert adaptive.choose()["workers"] == 2
    assert AdaptiveMiningAgent(max_workers=1, cpu_budget=75).choose()["workers"] == 1
    controller = SelfLearningMiningController(
        max_workers=2, cpu_budget=75, learning_path=":memory-learning-test.jsonl")
    choice = controller.choose()
    assert 1 <= choice["workers"] <= 2
    store = LearningStore(":memory-learning-test.jsonl")
    store.add(1, 1000.0, None)
    assert store.summary()[1]["samples"] == 1
    try:
        Path(":memory-learning-test.jsonl").unlink()
    except OSError:
        pass
    assert ThermalMonitor().status()["status"] in ("normal", "hot", "critical", "unavailable")
    assert "cpu_count" in device_report()
    print(f"MAD MINER {VERSION} self-test: PASS")


def paper_mode(args, audit):
    print("MAD MINER v6.0 — PAPER MODE")
    print("No pool connection and no Bitcoin is mined in paper mode.")
    audit.write("paper_session_started", workers=args.workers)
    delta = Delta66(audit)
    try:
        snapshot = delta.ingest()
        print(json.dumps(snapshot, indent=2))
        print("\n--- PSYCHIE COLLECTIVE INTELLIGENCE ---")
        print(json.dumps(PsychieCoordinator(audit, args.memory).run(
            snapshot, min(32, os.cpu_count() or 1)), indent=2))
    except (OSError, urllib.error.URLError, ValueError, json.JSONDecodeError) as exc:
        print("Delta-66 feed unavailable:", exc)
        audit.write("market_feed_error", error=str(exc))
    audit.write("paper_session_finished")


class XMRigTelemetrySiphon:
    """Hash XMRig console telemetry into a separate chained JSONL stream."""
    def __init__(self, path):
        self.path = Path(path)
        self.previous = bytes(32)
        self.sequence = 0

    def write(self, line):
        raw = line.rstrip("\r\n").encode("utf-8", "replace")
        micro = hashlib.blake2s(raw, digest_size=16, person=b"MADV17").digest()
        self.sequence += 1
        chain = hashlib.blake2s(
            self.previous + self.sequence.to_bytes(8, "big") + micro,
            digest_size=32, person=b"MADCH17"
        ).digest()
        row = {
            "timestamp": utc_now(), "sequence": self.sequence,
            "source": "xmrig_console_telemetry", "payload_bytes": len(raw),
            "microhash_blake2s_128": micro.hex(),
            "previous_chain": self.previous.hex(),
            "chain_hash_blake2s_256": chain.hex(),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n")
        self.previous = chain


def _read_first(paths):
    for item in paths:
        try:
            value = Path(item).read_text(encoding="utf-8").strip()
            if value:
                return value
        except (OSError, UnicodeError):
            pass
    return None


def battery_status():
    roots = list(Path("/sys/class/power_supply").glob("*") ) if Path("/sys/class/power_supply").exists() else []
    batteries = []
    plugged = False
    for root in roots:
        typ = _read_first([root / "type"])
        if typ == "Battery":
            cap = _read_first([root / "capacity"])
            status = _read_first([root / "status"])
            try:
                pct = int(cap) if cap is not None else None
            except ValueError:
                pct = None
            batteries.append({"name": root.name, "percent": pct, "status": status})
        elif typ in ("Mains", "USB", "USB_C", "Wireless"):
            online = _read_first([root / "online"])
            plugged = plugged or online == "1"
    known = [x["percent"] for x in batteries if x["percent"] is not None]
    return {"available": bool(batteries), "percent": min(known) if known else None,
            "plugged_in": plugged, "batteries": batteries}


def device_report():
    thermal = ThermalMonitor().status()
    battery = battery_status()
    try:
        stat = os.statvfs(str(Path.home()))
        free_gb = round(stat.f_bavail * stat.f_frsize / (1024 ** 3), 2)
    except (AttributeError, OSError):
        free_gb = None
    return {"platform": sys.platform, "android": "ANDROID_ROOT" in os.environ or "ANDROID_DATA" in os.environ,
            "machine": __import__("platform").machine(), "cpu_count": os.cpu_count(),
            "thermal": thermal, "battery": battery, "home_free_gb": free_gb,
            "randomx_note": "RandomX fast mode needs substantial memory; verify available RAM before starting."}


def effective_cpu_percent(args):
    requested = int(args.cpu_percent)
    if not getattr(args, "auto_tune", False):
        return requested
    report = device_report()
    thermal = report["thermal"]
    battery = report["battery"]
    tuned = min(requested, 40 if report["android"] else 60)
    temp = thermal.get("temperature_c")
    if temp is not None:
        if temp >= 80:
            tuned = min(tuned, 20)
        elif temp >= 75:
            tuned = min(tuned, 30)
    pct = battery.get("percent")
    if pct is not None and not battery.get("plugged_in"):
        if pct <= 25:
            tuned = min(tuned, 15)
        elif pct <= 40:
            tuned = min(tuned, 25)
    return max(10, tuned)


def run_randomx(args, audit):
    """Run RandomX through XMRig; Psychie remains the supervisor/audit layer."""
    executable = shutil.which(args.xmrig) if os.path.sep not in args.xmrig else args.xmrig
    if not args.pool or not args.user or args.user == DEFAULT_USER:
        print("RandomX live mode requires --pool HOST:PORT and --user WALLET_OR_ACCOUNT.WORKER.", file=sys.stderr)
        return 2
    if not 10 <= args.cpu_percent <= 100:
        print("--cpu-percent must be between 10 and 100.", file=sys.stderr)
        return 2
    pool = {
        "algo": args.algo, "url": args.pool, "user": args.user,
        "pass": args.password, "keepalive": True, "tls": bool(args.tls),
    }
    config = {
        "autosave": False, "background": False, "colors": False,
        "title": "MAD MINER PSYCHIE V18 RandomX",
        "randomx": {"init": -1, "mode": args.randomx_mode,
                    "1gb-pages": False, "rdmsr": True, "wrmsr": False, "numa": True},
        "cpu": {"enabled": True, "huge-pages": True, "yield": True,
                "max-threads-hint": effective_cpu_percent(args)},
        "opencl": {"enabled": bool(args.opencl)},
        "cuda": {"enabled": bool(args.cuda)},
        "pools": [pool], "print-time": 60, "health-print-time": 60,
        "retries": 5, "retry-pause": 5, "syslog": False, "watch": True,
    }
    config_path = Path(args.randomx_config)
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    audit.write("randomx_config_written", config=str(config_path), pool=args.pool,
                algorithm=args.algo, cpu_percent=effective_cpu_percent(args),
                cuda=args.cuda, opencl=args.opencl)
    if not args.start:
        print(f"RandomX config written: {config_path}\nNo mining started. Add --start to launch XMRig.")
        return 0
    if not executable or not Path(executable).is_file():
        print("XMRig executable not found. Install XMRig or pass --xmrig /path/to/xmrig.", file=sys.stderr)
        return 2
    telemetry = XMRigTelemetrySiphon(args.xmrig_telemetry)
    audit.write("randomx_session_starting", pool=args.pool, algorithm=args.algo)
    command = [executable, "-c", str(config_path)]
    try:
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace", bufsize=1)
        assert proc.stdout is not None
        output_queue = queue.Queue()
        def _reader():
            for output_line in proc.stdout:
                output_queue.put(output_line)
            output_queue.put(None)
        threading.Thread(target=_reader, name="xmrig-output-reader", daemon=True).start()
        last_health_check = 0.0
        stream_done = False
        while proc.poll() is None or not stream_done:
            try:
                line = output_queue.get(timeout=1.0)
                if line is None:
                    stream_done = True
                else:
                    print(line, end="")
                    try:
                        telemetry.write(line)
                    except OSError as exc:
                        print(f"Telemetry write warning: {exc}", file=sys.stderr)
            except queue.Empty:
                pass
            now_mono = time.monotonic()
            if now_mono - last_health_check >= 10:
                last_health_check = now_mono
                health = device_report()
                temp = health["thermal"].get("temperature_c")
                batt = health["battery"]
                audit.write("device_health_check", thermal=health["thermal"], battery=batt)
                if temp is not None and temp >= args.thermal_stop:
                    audit.write("thermal_watchdog_stop", temperature_c=temp, limit_c=args.thermal_stop)
                    print(f"\nTHERMAL SAFETY STOP: {temp:.1f} C >= {args.thermal_stop:.1f} C", file=sys.stderr)
                    proc.terminate()
                    break
                if (batt.get("percent") is not None and not batt.get("plugged_in")
                        and batt["percent"] <= args.battery_floor):
                    audit.write("battery_watchdog_stop", battery_percent=batt["percent"], floor=args.battery_floor)
                    print("\nBATTERY SAFETY STOP: device is unplugged and battery is low.", file=sys.stderr)
                    proc.terminate()
                    break
        try:
            code = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            code = proc.wait()
        audit.write("randomx_session_ended", return_code=code,
                    telemetry_records=telemetry.sequence)
        return code
    except KeyboardInterrupt:
        if 'proc' in locals() and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        audit.write("randomx_session_stopped", telemetry_records=telemetry.sequence)
        print("\nRandomX mining stopped.")
        return 130
    except OSError as exc:
        audit.write("randomx_launch_error", error=str(exc))
        print(f"Could not launch XMRig: {exc}", file=sys.stderr)
        return 2


def main():
    parser = argparse.ArgumentParser(
        description="MAD MINER PSYCHIE V18 — Android-aware adaptive supervisor + thermal watchdog"
    )
    parser.add_argument("--engine", choices=("sha256d", "randomx"), default="sha256d",
                        help="sha256d uses the built-in Python Stratum engine; randomx delegates hashing to XMRig")
    parser.add_argument("--xmrig", default="xmrig", help="XMRig executable path for --engine randomx")
    parser.add_argument("--pool", help="RandomX pool HOST:PORT (required for --engine randomx)")
    parser.add_argument("--algo", default="rx/0", help="pool's exact RandomX algorithm identifier")
    parser.add_argument("--tls", action="store_true", help="enable TLS for RandomX pool")
    parser.add_argument("--cpu-percent", type=int, default=50, help="XMRig CPU thread hint, 10..100")
    parser.add_argument("--randomx-mode", choices=("auto", "fast", "light"), default="auto")
    parser.add_argument("--cuda", action="store_true", help="enable XMRig CUDA backend if supported")
    parser.add_argument("--opencl", action="store_true", help="enable XMRig OpenCL backend if supported")
    parser.add_argument("--randomx-config", default="mad_miner_v17_xmrig.json")
    parser.add_argument("--xmrig-telemetry", default="mad_miner_v17_xmrig_microhashes.jsonl")
    parser.add_argument("--start", action="store_true", help="start XMRig (RandomX only); otherwise only write config")
    parser.add_argument("--mode", choices=("paper", "live"), default="paper",
                        help="paper is the safe default; live explicitly connects to a pool")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--user", default=DEFAULT_USER, help="pool account.worker")
    parser.add_argument("--password", default="x")
    parser.add_argument("--workers", type=int, default=min(4, os.cpu_count() or 1),
                        help="maximum worker ceiling (adaptive mode may choose fewer)")
    parser.add_argument("--cpu-budget", type=float, default=75.0,
                        help="maximum estimated CPU budget for adaptive mode (10..100)")
    parser.add_argument("--fixed-workers", action="store_true",
                        help="disable PSYCHIE worker adaptation and use --workers exactly")
    parser.add_argument("--audit", default=DEFAULT_AUDIT)
    parser.add_argument("--memory", default=DEFAULT_MEMORY,
                        help="PSYCHIE append-only memory JSONL path")
    parser.add_argument("--learning", default=DEFAULT_LEARNING,
                        help="measured hashrate history JSONL path")
    parser.add_argument("--microhash-log", default=DEFAULT_MICROHASH,
                        help="continuous microhash fingerprint JSONL path")
    parser.add_argument("--no-microhash-siphon", action="store_true",
                        help="disable the telemetry microhash stream")
    parser.add_argument("--verify-microhash-log", metavar="PATH",
                        help="verify a saved microhash chain and exit")
    parser.add_argument("--thermal-warning", type=float, default=80.0,
                        help="reduce to one worker at or above this Celsius reading")
    parser.add_argument("--thermal-critical", type=float, default=85.0,
                        help="critical thermal threshold; limits next job to one worker")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--device-report", action="store_true", help="show Android/Linux CPU, battery, storage and thermal status")
    parser.add_argument("--auto-tune", action="store_true", help="derive a conservative initial RandomX CPU hint from device state")
    parser.add_argument("--thermal-stop", type=float, default=87.0, help="stop RandomX if reported thermal-zone temperature reaches this Celsius value")
    parser.add_argument("--battery-floor", type=int, default=20, help="when unplugged, stop RandomX at or below this battery percentage")
    parser.add_argument("--analyze-once", action="store_true",
                        help="fetch one Delta-66 snapshot and exit")
    args = parser.parse_args()
    args.adaptive_workers = not args.fixed_workers

    if args.self_test:
        self_test()
        return 0
    if args.verify_microhash_log:
        result = verify_microhash_log(args.verify_microhash_log)
        print(json.dumps(result, indent=2))
        return 0 if result["passed"] else 2
    if not 0 <= args.battery_floor <= 100 or not 70 <= args.thermal_stop <= 110:
        parser.error("battery floor must be 0..100 and thermal stop 70..110 C")
    if args.device_report:
        print(json.dumps(device_report(), indent=2))
        if not args.start and not args.analyze_once:
            return 0
    if not 1 <= args.port <= 65535:
        parser.error("--port must be in 1..65535")
    if not 1 <= args.workers <= min(32, os.cpu_count() or 1):
        parser.error("--workers must be between 1 and detected CPUs (max 32)")
    if not math.isfinite(args.cpu_budget) or not 10.0 <= args.cpu_budget <= 100.0:
        parser.error("--cpu-budget must be between 10 and 100")
    if (not math.isfinite(args.thermal_warning) or
            not math.isfinite(args.thermal_critical) or
            args.thermal_warning < 40 or
            args.thermal_critical <= args.thermal_warning or
            args.thermal_critical > 110):
        parser.error("thermal thresholds must satisfy 40 <= warning < critical <= 110")
    if args.mode == "live" and (not args.user or args.user == DEFAULT_USER or " " in args.user):
        parser.error("live mode requires --user ACCOUNT.WORKER; replace the placeholder")
    audit = AuditLog(args.audit, None if args.no_microhash_siphon else args.microhash_log)
    globals()["_MAD_MINER_ACTIVE_AUDIT"] = audit

    if args.engine == "randomx":
        try:
            return run_randomx(args, audit)
        finally:
            audit.close()

    if args.analyze_once:
        try:
            snapshot = Delta66(audit).ingest()
            print(json.dumps(snapshot, indent=2))
            print("\n--- PSYCHIE COLLECTIVE INTELLIGENCE ---")
            print(json.dumps(PsychieCoordinator(audit, args.memory).run(
                snapshot, min(32, os.cpu_count() or 1)), indent=2))
            return 0
        except (OSError, urllib.error.URLError, ValueError, json.JSONDecodeError) as exc:
            print("Delta-66 analysis failed:", exc, file=sys.stderr)
            return 2

    if args.mode == "paper":
        paper_mode(args, audit)
        return 0

    print("WARNING: LIVE POOL MINING ENABLED. CPU SHA-256d is generally uncompetitive.")
    audit.write("live_session_starting", host=args.host, port=args.port,
                worker=args.user, workers=args.workers)
    try:
        while True:
            miner = StratumMiner(args, audit)
            try:
                miner.run()
            except KeyboardInterrupt:
                print("\nStopped by user.")
                audit.write("live_session_stopped")
                return 130
            except (OSError, ssl.SSLError, ConnectionError, ValueError) as exc:
                print("\nPool connection ended:", exc, file=sys.stderr)
                audit.write("pool_connection_error", error=str(exc))
                print("Reconnecting in 10 seconds...", file=sys.stderr)
                time.sleep(10)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    mp.freeze_support()
    try:
        sys.exit(main())
    finally:
        # main() creates the audit object after argument parsing; locate it through
        # the module-level registry only when one was created.
        _active_audit = globals().get("_MAD_MINER_ACTIVE_AUDIT")
        if _active_audit is not None:
            _active_audit.close()
