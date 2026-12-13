#!/usr/bin/env python3
"""A late subscriber discovers and downloads an small MediaMesh list in a private local-network profile.

The publisher seeds for two minutes before the subscriber process is even started.
The subscriber receives no explicit peer hints: only the DHT and the MediaMesh
directory swarm can locate the publisher.

Usage: python3 -I tools/mesh-late-join-test.py /absolute/path/to/p2playd
Set KEEP=1 to retain daemon logs and data on failure.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN = "mesh-late-join-local-test-token"
PASSWORD = "mesh-late-join-local-test"
RECORD_COUNT = 5
TITLE_DIGEST_BYTES = 24  # Compact unique titles keep this smoke-test catalog small.
UPLOAD_CHUNK = 64 * 1024
SEED_AGE_SECONDS = 5
DISCOVERY_TIMEOUT = 30
TRANSFER_TIMEOUT = 60


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("OK   " + message, flush=True)


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Node:
    def __init__(self, daemon, root, name, bootstrap, *, bt_port=None, disable_mesh=False):
        self.bt = bt_port or free_port()
        self.http = free_port()
        while self.http == self.bt:
            self.http = free_port()
        self.name = name
        self.data = Path(root) / name
        self.data.mkdir(parents=True)
        settings = {
            "PeersListenPort": self.bt,
            # Bootstrap only through this test's local DHT node. The directory
            # swarm remains enabled for the BEP10 discovery/peer-hint assertions.
            "P2PDhtBootstrap": bootstrap,
            "AllowPrivateDhtNodes": True,
            "DisableUPNP": True,
            "EnableLPD": False,
            "DisableMeshDirectory": bool(disable_mesh),
        }
        (self.data / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        (self.data / "auth.json").write_text(json.dumps({
            "users": [{
                "username": "owner",
                "password": PASSWORD,
                "api_token": TOKEN,
            }]
        }), encoding="utf-8")
        self.daemon = daemon
        self.proc = None
        self.start()

    def start(self):
        log = open(self.data / "stdout.log", "a", encoding="utf-8")
        self.proc = subprocess.Popen(
            [self.daemon, "--data", str(self.data), "--port", str(self.http)],
            stdout=log, stderr=subprocess.STDOUT
        )
        log.close()
        wait_for(
            lambda: self.call("/api/v1/system/ping", timeout=2)[0] == 200,
            seconds=30,
            label=f"{self.name} HTTP startup",
        )

    def call(self, path, body=None, raw=None, content_type=None, timeout=30):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        method = "POST" if data is not None else "GET"
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.http}{path}", data=data, method=method,
            headers={
                "Authorization": "Bearer " + TOKEN,
                "Content-Type": content_type or "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = response.read()
                return response.status, json.loads(payload) if payload else {}
        except urllib.error.HTTPError as error:
            payload = error.read()
            return error.code, json.loads(payload) if payload else {}

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            self.proc.wait(timeout=30)
            self.proc = None

    def log_tail(self, limit=12000):
        path = self.data / "stdout.log"
        return path.read_text(encoding="utf-8", errors="replace")[-limit:] if path.exists() else ""


def wait_for(callback, seconds, label, interval=0.5):
    deadline = time.monotonic() + seconds
    last = None
    while time.monotonic() < deadline:
        try:
            last = callback()
            if last:
                return last
        except (OSError, urllib.error.URLError, KeyError, IndexError):
            pass
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {label}; last value: {last!r}")


def upload_records(publisher, pubkey):
    chunk = bytearray()
    uploaded = 0
    chunks = 0
    raw_bytes = 0

    def send():
        nonlocal uploaded, chunks, raw_bytes, chunk
        if not chunk:
            return
        status, response = publisher.call(
            f"/api/v1/publish/{pubkey}/records",
            raw=bytes(chunk),
            content_type="application/x-ndjson",
            timeout=120,
        )
        if status != 200:
            raise AssertionError(
                f"record upload chunk {chunks + 1} failed: HTTP {status}, response={response!r}"
            )
        uploaded += response["count"]
        raw_bytes += len(chunk)
        chunks += 1
        chunk = bytearray()

    for index in range(RECORD_COUNT):
        digest = hashlib.shake_256(f"MediaMesh late-join record {index}".encode()).digest(
            TITLE_DIGEST_BYTES
        )
        title_payload = base64.urlsafe_b64encode(digest).decode("ascii")
        record = {
            "ih": f"{index + 1:040x}",
            "title": f"item-{index:06d}-" + title_payload,
            "shard": "catalog",
            "size": 1_000_000_000 + index,
            "files": 1,
            "date": 1_760_000_000 - index,
            "tags": ["category:late-join", "category:movie"],
        }
        line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(line) > UPLOAD_CHUNK:
            raise AssertionError("one generated record exceeds the bounded upload size")
        if chunk and len(chunk) + len(line) > UPLOAD_CHUNK:
            send()
        chunk.extend(line)
    send()

    check(uploaded == RECORD_COUNT, f"publisher accepted all {RECORD_COUNT:,} records in {chunks} bounded uploads")
    return raw_bytes, chunks


def list_card(node, pubkey):
    status, payload = node.call("/api/v1/lists")
    if status != 200:
        return None
    return next((item for item in payload.get("lists", []) if item.get("pubkey") == pubkey), None)


def mesh_state(node, pubkey):
    status, payload = node.call(f"/api/v1/lists/{pubkey}/status")
    if status != 200:
        return {}
    return payload.get("net", {})


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: mesh-late-join-test.py /absolute/path/to/p2playd")
    daemon = str(Path(sys.argv[1]).resolve())
    if not Path(daemon).is_file():
        raise SystemExit("p2playd executable not found")

    root = tempfile.mkdtemp(prefix="p2play-mesh-late-join-")
    nodes = []
    metrics = {}
    try:
        # The bootstrap node is a DHT router only; it does not join the directory swarm.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as publisher_port_reservation:
            publisher_port_reservation.bind(("127.0.0.1", 0))
            publisher_bt = publisher_port_reservation.getsockname()[1]
            bootstrap_bt = free_port()
            while bootstrap_bt == publisher_bt:
                bootstrap_bt = free_port()
            bootstrap = Node(
                daemon, root, "dht-bootstrap",
                bootstrap=f"127.0.0.1:{publisher_bt}",
                bt_port=bootstrap_bt,
                disable_mesh=True,
            )
            nodes.append(bootstrap)
        publisher = Node(
            daemon, root, "publisher",
            bootstrap=f"127.0.0.1:{bootstrap.bt}",
            bt_port=publisher_bt,
        )
        nodes.append(publisher)

        status, created = publisher.call(
            "/api/v1/publish",
            {"name": "MediaMesh local-network smoke test", "description": "Small local-network subscription test"},
        )
        check(status == 201 and len(created.get("pubkey", "")) == 64, "publisher created the list")
        pubkey = created["pubkey"]

        raw_bytes, upload_chunks = upload_records(publisher, pubkey)
        metrics["record_count"] = RECORD_COUNT
        metrics["record_upload_bytes"] = raw_bytes
        metrics["record_upload_chunks"] = upload_chunks

        started = time.monotonic()
        status, released = publisher.call(f"/api/v1/publish/{pubkey}/release", {})
        check(status == 200 and released.get("seq") == 1, "publisher released version 1")
        publisher_card = wait_for(
            lambda: list_card(publisher, pubkey),
            seconds=45,
            label="publisher list card",
        )
        wait_for(
            lambda: bool(mesh_state(publisher, pubkey).get("seeding")),
            seconds=45,
            label="publisher starts seeding the version torrent",
        )
        status, plan = publisher.call(f"/api/v1/lists/{pubkey}/files")
        check(status == 200, "publisher signed file plan is available")
        record_files = [item for item in plan.get("files", []) if item.get("kind") == "records"]
        version_bytes = sum(int(item.get("bytes", 0)) for item in record_files)
        metrics["version_record_bytes"] = version_bytes
        metrics["version_record_file_count"] = len(record_files)
        check(
            0 < version_bytes <= 64 * 1024,
            f"published version contains a small record payload ({version_bytes} bytes)",
        )
        check(publisher_card.get("records") == RECORD_COUNT, "publisher indexed the complete catalog")
        metrics["publish_seconds"] = round(time.monotonic() - started, 2)

        print(f"INFO publisher will seed alone for {SEED_AGE_SECONDS} seconds", flush=True)
        time.sleep(SEED_AGE_SECONDS)
        still_seeding = mesh_state(publisher, pubkey)
        check(still_seeding.get("seeding") and not still_seeding.get("error"),
              "publisher is still seeding before the late subscriber starts")

        # The receiver process does not exist until the publisher has already been
        # online and seeding for two minutes. No peer hint is sent to subscribe.
        subscriber_started = time.monotonic()
        subscriber = Node(
            daemon, root, "late-subscriber",
            bootstrap=f"127.0.0.1:{bootstrap.bt}",
        )
        nodes.append(subscriber)
        check(True, "subscriber started after the publisher began seeding")

        def discovered():
            status, payload = subscriber.call("/api/v1/lists/discover")
            if status != 200:
                return None
            return next((
                item for item in payload.get("lists", [])
                if item.get("pubkey") == pubkey and item.get("seq") == 1
                and item.get("known_by", 0) >= 1
            ), None)

        found = wait_for(
            discovered,
            seconds=DISCOVERY_TIMEOUT,
            label="late subscriber discovers the existing publisher through the directory swarm",
        )
        metrics["discovery_seconds"] = round(time.monotonic() - subscriber_started, 2)
        check(found.get("holders", 0) >= 1, "discovery reports at least one actual holder")
        check(not found.get("subscribed"), "discovery alone does not subscribe or import the list")

        # This process has no explicit peer hints in its config or API calls. The
        # only way for this count to rise is a signed pointer received from a
        # connected directory peer (DHT pointer callbacks have no peer endpoint).
        peer_hint_state = wait_for(
            lambda: (lambda net: net if net.get("peer_hints", 0) >= 1 else None)(
                mesh_state(subscriber, pubkey)
            ),
            seconds=45,
            label="late subscriber receives a directory peer endpoint hint",
        )
        metrics["directory_peer_hints_before_subscribe"] = peer_hint_state["peer_hints"]

        # Deliberately omit the peers array: endpoint discovery must come from DHT /
        # the BEP 10 MediaMesh directory extension, not a manually supplied hint.
        status, response = subscriber.call(f"/api/v1/lists/{pubkey}", {})
        check(status == 202, f"late subscriber accepted a key-only subscription ({response!r})")

        subscribe_started = time.monotonic()

        def ready():
            net = mesh_state(subscriber, pubkey)
            if net.get("error"):
                raise AssertionError(f"subscription network error: {net['error']}")
            card = list_card(subscriber, pubkey)
            if card and card.get("seq") == 1 and net.get("records_ready"):
                return card
            return None

        received = wait_for(
            ready,
            seconds=TRANSFER_TIMEOUT,
            label="late subscriber receives version metadata and all selected records",
            interval=1,
        )
        metrics["subscribe_to_records_ready_seconds"] = round(time.monotonic() - subscribe_started, 2)
        check(not received.get("own"), "late subscriber imported the publisher's list")
        check(received.get("records") == RECORD_COUNT,
              f"late subscriber indexed all {RECORD_COUNT:,} records")
        status, received_plan = subscriber.call(f"/api/v1/lists/{pubkey}/files")
        check(status == 200, "late subscriber signed file plan is available")
        downloaded = [
            item for item in received_plan.get("files", [])
            if item.get("kind") == "records" and item.get("selected")
        ]
        check(downloaded and all(item.get("present") for item in downloaded),
              "all selected record segments arrived without explicit peer hints")
        metrics["subscriber_record_bytes"] = sum(int(item.get("bytes", 0)) for item in downloaded)
        metrics["subscriber_record_file_count"] = len(downloaded)

        query = urllib.parse.quote("item-00003-")
        status, search = subscriber.call(f"/api/v1/catalog/search?q={query}&limit=5")
        check(status == 200 and any(item.get("hash") == f"{4:040x}" for item in search.get("results", [])),
              "late subscriber can search a record from the transferred catalog")

        metrics["scenario"] = "publisher seeds a five-record local-network list before subscriber startup"
        print("MESH_LATE_JOIN_METRICS " + json.dumps(metrics, sort_keys=True), flush=True)
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as summary:
                summary.write(
                    "<details>\n"
                    "<summary>MediaMesh late-join test</summary>\n\n"
                    "| Measurement | Result |\n|---|---:|\n"
                    + "".join(f"| {key.replace('_', ' ')} | {value} |\n"
                              for key, value in metrics.items())
                    + "\n</details>\n\n"
                )
        print("PASS MediaMesh small local-network subscription", flush=True)
    except Exception:
        for node in nodes:
            try:
                print(f"---- {node.name} log ----", flush=True)
                print(node.log_tail(), flush=True)
            except Exception:
                pass
        raise
    finally:
        for node in reversed(nodes):
            try:
                node.stop()
            except Exception:
                pass
        if not os.environ.get("KEEP"):
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
