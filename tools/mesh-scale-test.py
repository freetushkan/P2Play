#!/usr/bin/env python3
"""Measure a large MediaMesh list with two real p2playd processes.

Usage:
  python3 -I tools/mesh-scale-test.py /absolute/path/to/p2playd

The profile publishes a multi-segment catalog, transfers only one selected shard,
then fetches the maximum-size description and poster on demand. It reports disk,
loopback traffic, RSS and elapsed-time measurements; platform-sensitive timings
are reported rather than used as brittle pass/fail thresholds.
"""
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

HELPERS = runpy.run_path(str(Path(__file__).with_name("peer-items-test.py")))
Node = HELPERS["Node"]
TOKEN = HELPERS["TOKEN"]

MIB = 1024 * 1024
DESCRIPTION_LIMIT = 64 * 1024
POSTER_LIMIT = 2 * MIB
RECORD_BUDGET = 64 * MIB
MEDIA_BUDGET = 8 * MIB
CACHE_BUDGET = 8 * MIB
MOVIE_RECORDS = 100_000
SERIES_RECORDS = 512


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("OK   " + message, flush=True)


def wait_for(callback, seconds=150, interval=0.25, label="condition"):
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


def post_raw(node, path, data, content_type):
    request = urllib.request.Request(
        f"http://127.0.0.1:{node.http}{path}",
        data=data,
        headers={"Authorization": "Bearer " + TOKEN, "Content-Type": content_type},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as error:
        return error.code, error.read(), error.headers


def get_raw(node, path):
    request = urllib.request.Request(
        f"http://127.0.0.1:{node.http}{path}",
        headers={"Authorization": "Bearer " + TOKEN},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as error:
        return error.code, error.read(), error.headers


def tree_bytes(path):
    path = Path(path)
    if not path.exists():
        return 0
    total = 0
    for current, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            item = Path(current) / name
            try:
                if not item.is_symlink():
                    total += item.stat().st_size
            except FileNotFoundError:
                pass
    return total


def tree_file_count(path):
    path = Path(path)
    if not path.exists():
        return 0
    return sum(
        1 for current, _dirs, files in os.walk(path, followlinks=False)
        for name in files
        if not (Path(current) / name).is_symlink()
    )


def loopback_counters():
    root = Path("/sys/class/net/lo/statistics")
    return {
        "rx": int((root / "rx_bytes").read_text()),
        "tx": int((root / "tx_bytes").read_text()),
    }


def proc_memory(pid):
    root = Path(f"/proc/{pid}")
    values = {}
    for line in (root / "status").read_text().splitlines():
        if line.startswith(("VmRSS:", "VmHWM:")):
            key, value, *_ = line.split()
            values[key.rstrip(":")] = int(value) * 1024

    # /proc/<pid>/stat stores user/system CPU ticks after the command name.
    # Split after the final ')' because comm itself may contain spaces/parentheses.
    stat_fields = (root / "stat").read_text().rsplit(")", 1)[1].split()
    ticks_per_second = os.sysconf("SC_CLK_TCK")
    values["cpu_seconds"] = (
        int(stat_fields[11]) + int(stat_fields[12])
    ) / ticks_per_second

    # Distinguish logical process I/O from physical storage I/O. rchar/wchar
    # include page-cache traffic; read_bytes/write_bytes count storage transfers.
    for line in (root / "io").read_text().splitlines():
        key, value = line.split(":", 1)
        if key in ("rchar", "wchar", "read_bytes", "write_bytes"):
            values[key] = int(value.strip())
    return values


def build_records(description_ref, poster_ref):
    lines = []
    for i in range(MOVIE_RECORDS):
        # Near-limit titles make the normalized NDJSON cross the publisher's
        # 8 MiB split boundary without duplicating two media references in
        # every record. One representative record exercises both media refs.
        record = {
            "ih": f"{i + 1:040x}",
            "title": f"Catalog Feature {i:06d} " + ("x" * 300),
            "shard": "movies",
            "size": 1_400_000_000 + i,
            "files": 1,
            "date": 1_760_000_000 - i,
            "tags": ["benchmark", "feature"],
        }
        if i == 0:
            record["description_ref"] = description_ref
            record["poster_ref"] = poster_ref
        lines.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    for i in range(SERIES_RECORDS):
        record = {
            "ih": f"{MOVIE_RECORDS + i + 1:040x}",
            "title": f"Catalog Series {i:05d}",
            "shard": "series",
            "size": 850_000_000 + i,
            "files": 12,
            "date": 1_750_000_000 - i,
            "tags": ["benchmark", "series"],
        }
        lines.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    return ("\n".join(lines) + "\n").encode("utf-8")


def metrics_summary(metrics):
    return (
        "## MediaMesh large-catalog profile\n\n"
        "| Measurement | Result |\n|---|---:|\n"
        + "".join(f"| {key.replace('_', ' ')} | {value} |\n"
                  for key, value in metrics.items())
    )


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: mesh-scale-test.py /absolute/path/to/p2playd")
    daemon = str(Path(sys.argv[1]).resolve())
    if not Path(daemon).is_file():
        raise SystemExit("p2playd executable not found")

    root = tempfile.mkdtemp(prefix="p2play-mesh-scale-")
    nodes = []
    metrics = {}
    try:
        publisher = Node(daemon, root, "publisher")
        nodes.append(publisher)
        subscriber = Node(daemon, root, "subscriber")
        nodes.append(subscriber)

        status, created = publisher.call(
            "/api/v1/publish", {"name": "Large catalog resource profile",
                             "description": "Synthetic acceptance profile"}
        )
        check(status == 201 and len(created.get("pubkey", "")) == 64,
              "publisher list created")
        pubkey = created["pubkey"]

        description = b"D" * DESCRIPTION_LIMIT
        poster = b"\xff\xd8\xff" + b"P" * (POSTER_LIMIT - 5) + b"\xff\xd9"
        status, body, _ = post_raw(
            publisher, f"/api/v1/publish/{pubkey}/media/description",
            description, "text/plain; charset=utf-8"
        )
        check(status == 201, "64 KiB UTF-8 description accepted")
        description_ref = json.loads(body)
        status, body, _ = post_raw(
            publisher, f"/api/v1/publish/{pubkey}/media/poster",
            poster, "image/jpeg"
        )
        check(status == 201, "2 MiB poster accepted")
        poster_ref = json.loads(body)

        status, _body, _ = post_raw(
            publisher, f"/api/v1/publish/{pubkey}/media/description",
            description + b"x", "text/plain; charset=utf-8"
        )
        check(status == 400, "description above 64 KiB refused")
        status, _body, _ = post_raw(
            publisher, f"/api/v1/publish/{pubkey}/media/poster",
            poster + b"x", "image/jpeg"
        )
        check(status == 400, "poster above 2 MiB refused")

        ndjson = build_records(description_ref, poster_ref)
        check(40 * MIB < len(ndjson) < 55 * MIB,
              f"100k-record catalog payload exercises multiple 8 MiB segment splits ({len(ndjson)} bytes)")
        metrics["record_upload_bytes"] = len(ndjson)
        metrics["movie_records"] = MOVIE_RECORDS
        metrics["unselected_series_records"] = SERIES_RECORDS
        metrics["description_bytes"] = len(description)
        metrics["poster_bytes"] = len(poster)

        started = time.monotonic()
        # /records intentionally retains the ordinary 16 MiB request-body cap.
        # Send the 100k fixture as several newline-aligned NDJSON uploads rather
        # than weakening the production API limit for this test.
        upload_limit = 8 * MIB
        upload_position = 0
        uploaded_records = 0
        upload_chunks = 0
        while upload_position < len(ndjson):
            upload_end = min(len(ndjson), upload_position + upload_limit)
            if upload_end < len(ndjson):
                newline = ndjson.rfind(b"\n", upload_position, upload_end)
                if newline < upload_position:
                    raise AssertionError("an NDJSON record exceeds the chunk upload limit")
                upload_end = newline + 1
            chunk = ndjson[upload_position:upload_end]
            status, accepted, _ = post_raw(
                publisher, f"/api/v1/publish/{pubkey}/records",
                chunk, "application/x-ndjson"
            )
            if status != 200:
                raise AssertionError(
                    f"record upload chunk {upload_chunks + 1} failed: HTTP {status}, "
                    f"{accepted[:1000]!r}"
                )
            uploaded_records += json.loads(accepted)["count"]
            upload_chunks += 1
            upload_position = upload_end
        check(uploaded_records == MOVIE_RECORDS + SERIES_RECORDS
              and publisher.call(f"/api/v1/publish/{pubkey}/status")[1]["pending"] == uploaded_records,
              f"all large-catalog records accepted in {upload_chunks} bounded NDJSON uploads")
        metrics["record_upload_chunks"] = upload_chunks
        status, released = publisher.call(f"/api/v1/publish/{pubkey}/release", {})
        check(status == 200 and released["records"] == MOVIE_RECORDS + SERIES_RECORDS,
              "multi-shard version released")
        metrics["publish_seconds"] = round(time.monotonic() - started, 3)

        wait_for(
            lambda: publisher.call("/api/v1/lists")[1]["lists"][0]["net"]["seeding"],
            seconds=30, label="publisher torrent seeding"
        )
        status, publisher_plan = publisher.call(f"/api/v1/lists/{pubkey}/files")
        check(status == 200, "publisher signed file plan available")
        publisher_files = publisher_plan["files"]
        movie_segments = [f for f in publisher_files
                          if f["kind"] == "records" and f["shard"] == "movies"]
        series_segments = [f for f in publisher_files
                           if f["kind"] == "records" and f["shard"] == "series"]
        media_packs = [f for f in publisher_files if f["kind"] in ("description", "poster")]
        check(len(movie_segments) >= 2,
              f"movie shard split into {len(movie_segments)} immutable record segments")
        check(all(0 < f["bytes"] <= 64 * MIB for f in movie_segments + series_segments),
              "all published record segments remain within the 64 MiB limit")
        check(len(media_packs) == 2 and all(f["bytes"] <= 16 * MIB for f in media_packs),
              "description and poster are held in bounded, separate media packs")
        publisher_dir = Path(publisher.data) / "lists" / pubkey
        metrics["publisher_list_disk_bytes"] = tree_bytes(publisher_dir)
        metrics["publisher_list_file_count"] = tree_file_count(publisher_dir)
        metrics["movie_segment_count"] = len(movie_segments)
        metrics["movie_segment_compressed_bytes"] = sum(f["bytes"] for f in movie_segments)
        metrics["series_segment_count"] = len(series_segments)
        metrics["media_pack_bytes"] = sum(f["bytes"] for f in media_packs)

        status, policy = subscriber.call(
            f"/api/v1/lists/{pubkey}/policy",
            {"shards": ["movies"], "record_bytes": RECORD_BUDGET,
             "media_bytes": MEDIA_BUDGET, "cache_bytes": CACHE_BUDGET,
             "mirror_media": False}
        )
        check(status == 200, "subscriber resource policy configured")
        before_subscribe = loopback_counters()
        started = time.monotonic()
        status, response = subscriber.call(
            f"/api/v1/lists/{pubkey}", {"peers": [f"127.0.0.1:{publisher.bt}"]}
        )
        check(status == 202, f"subscriber accepted peer-hinted subscription ({response})")

        def ready():
            for item in subscriber.lists():
                if item["pubkey"] == pubkey and item["seq"] == 1 and item["net"].get("records_ready"):
                    return item
            return None

        received = wait_for(ready, seconds=150, label="selected movie shard transfer")
        metrics["subscribe_seconds"] = round(time.monotonic() - started, 3)
        after_subscribe = loopback_counters()
        metrics["initial_loopback_rx_bytes"] = after_subscribe["rx"] - before_subscribe["rx"]
        metrics["initial_loopback_tx_bytes"] = after_subscribe["tx"] - before_subscribe["tx"]
        check(received["records"] == MOVIE_RECORDS,
              f"subscriber indexed exactly {MOVIE_RECORDS} selected records")
        check(subscriber.call(f"/api/v1/catalog/{MOVIE_RECORDS + 1:040x}")[0] == 404,
              "unselected series shard is absent from the subscriber index")

        status, subscriber_plan = subscriber.call(f"/api/v1/lists/{pubkey}/files")
        check(status == 200, "subscriber signed file plan available")
        received_files = subscriber_plan["files"]
        selected = [f for f in received_files if f["kind"] == "records" and f["shard"] == "movies"]
        unselected = [f for f in received_files if f["kind"] == "records" and f["shard"] == "series"]
        check(selected and all(f["selected"] and f["present"] for f in selected),
              "all selected movie segments are present")
        check(unselected and all(not f["selected"] and not f["present"] for f in unselected),
              "unselected series segments are not downloaded")
        subscriber_list_dir = Path(subscriber.data) / "lists" / pubkey
        subscriber_media_dir = subscriber_list_dir / "media"
        media_paths = {
            item["kind"]: subscriber_list_dir / item["path"]
            for item in media_packs
        }
        check(set(media_paths) == {"description", "poster"}
              and all(not path.exists() for path in media_paths.values()),
              "description/poster packs remain absent before either object is requested")

        query = urllib.parse.quote("Catalog Feature 01234")
        started = time.monotonic()
        status, result = subscriber.call(f"/api/v1/catalog/search?q={query}&limit=5")
        metrics["search_seconds"] = round(time.monotonic() - started, 4)
        check(status == 200 and any(r["hash"] == f"{1235:040x}" for r in result["results"]),
              "large catalog is searchable by indexed title")
        selected_record_bytes = sum(f["bytes"] for f in selected)
        check(selected_record_bytes <= RECORD_BUDGET,
              "selected record segments fit the configured 64 MiB record budget")
        metrics["selected_record_bytes"] = selected_record_bytes

        subscriber_dir = Path(subscriber.data) / "lists" / pubkey
        network_dir = Path(subscriber.data) / "lists" / ".network"
        cache_dir = Path(subscriber.data) / "mesh-local" / pubkey / "cache"
        metrics["subscriber_record_disk_bytes"] = tree_bytes(subscriber_dir)
        metrics["subscriber_record_file_count"] = tree_file_count(subscriber_dir)
        metrics["torrent_working_copy_bytes_before_media"] = tree_bytes(network_dir)
        metrics["media_cache_bytes_before_fetch"] = tree_bytes(cache_dir)

        before_media = loopback_counters()
        started = time.monotonic()
        poster_path = f"/api/v1/catalog/{1:040x}/poster?list={pubkey}"
        poster_result = wait_for(
            lambda: (lambda response: response if response[0] == 200 else None)(
                get_raw(subscriber, poster_path)
            ),
            seconds=90, interval=1.0, label="lazy maximum-size poster fetch"
        )
        metrics["poster_fetch_seconds"] = round(time.monotonic() - started, 3)
        check(poster_result[1] == poster, "lazy poster fetch returns verified 2 MiB bytes")
        check((cache_dir / poster_ref["sha256"]).stat().st_size == POSTER_LIMIT,
              "poster object cached by content hash")
        check(media_paths["poster"].is_file()
              and media_paths["poster"].stat().st_size == next(
                  item["bytes"] for item in media_packs if item["kind"] == "poster"
              ),
              "poster request fetches and verifies its complete signed pack")
        check(not media_paths["description"].exists(),
              "description pack remains absent until its object is requested")
        started = time.monotonic()
        description_path = f"/api/v1/catalog/{1:040x}/description?list={pubkey}"
        description_result = wait_for(
            lambda: (lambda response: response if response[0] == 200 else None)(
                get_raw(subscriber, description_path)
            ),
            seconds=60, interval=1.0, label="lazy maximum-size description fetch"
        )
        metrics["description_fetch_seconds"] = round(time.monotonic() - started, 3)
        check(description_result[1] == description, "lazy description fetch returns verified 64 KiB bytes")
        check((cache_dir / description_ref["sha256"]).stat().st_size == DESCRIPTION_LIMIT,
              "description object cached by content hash")
        after_media = loopback_counters()
        metrics["lazy_media_loopback_rx_bytes"] = after_media["rx"] - before_media["rx"]
        metrics["lazy_media_loopback_tx_bytes"] = after_media["tx"] - before_media["tx"]
        metrics["subscriber_media_cache_bytes"] = tree_bytes(cache_dir)
        metrics["torrent_working_copy_bytes_after_media"] = tree_bytes(network_dir)
        check(metrics["subscriber_media_cache_bytes"] == DESCRIPTION_LIMIT + POSTER_LIMIT,
              "lazy cache is bounded to the two requested media objects")
        check(media_paths["description"].is_file()
              and media_paths["description"].stat().st_size == next(
                  item["bytes"] for item in media_packs if item["kind"] == "description"
              ),
              "description request fetches its complete signed pack")
        check(media_paths["poster"].is_file(),
              "previously fetched poster pack remains available")

        # Media is now verified and cached. Stop the publisher to prove that the
        # subscriber can cold-start and serve both objects entirely from local cache.
        memory_before_restart = proc_memory(subscriber.proc.pid)
        publisher.stop()
        subscriber.stop()

        # The list is already present on disk. Restart explicitly in disk-backed
        # mode: startup must load signed cards/descriptors without materializing
        # the selected records into a temporary in-memory index.
        settings_path = Path(subscriber.data) / "settings.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        settings["CacheListsInMemory"] = False
        settings_path.write_text(json.dumps(settings), encoding="utf-8")

        started = time.monotonic()
        subscriber.start()
        metrics["disk_backed_cold_start_seconds"] = round(time.monotonic() - started, 3)
        memory_after_restart = proc_memory(subscriber.proc.pid)
        metrics["disk_backed_rss_after_start_bytes"] = memory_after_restart.get("VmRSS", 0)
        metrics["disk_backed_rss_high_water_after_start_bytes"] = memory_after_restart.get("VmHWM", 0)
        startup_log = (Path(subscriber.data) / "stdout.log").read_text(errors="replace")
        check("disk-backed index" in startup_log,
              "MediaMesh restart honored CacheListsInMemory=false")
        search_before = proc_memory(subscriber.proc.pid)
        search_times = []
        for iteration in range(50):
            search_started = time.monotonic()
            status, result = subscriber.call(f"/api/v1/catalog/search?q={query}&limit=5")
            search_times.append(time.monotonic() - search_started)
            if status != 200 or not any(r["hash"] == f"{1235:040x}" for r in result.get("results", [])):
                print(f"DEBUG disk-backed search {iteration + 1}: HTTP {status}, body={result!r}", flush=True)
                print("DEBUG subscriber log tail:\\n" +
                      (Path(subscriber.data) / "stdout.log").read_text(errors="replace")[-12000:], flush=True)
            check(status == 200 and any(r["hash"] == f"{1235:040x}" for r in result["results"]),
                  f"disk-backed search iteration {iteration + 1} finds the expected record")
        status, broad = subscriber.call("/api/v1/catalog/search?limit=5")
        check(status == 200 and len(broad["results"]) == 5
              and any(r["hash"] == f"{1:040x}" for r in broad["results"]),
              "unfiltered disk-backed search keeps only the best five records")
        search_after = proc_memory(subscriber.proc.pid)
        metrics["disk_backed_repeated_search_count"] = len(search_times)
        metrics["disk_backed_repeated_search_total_seconds"] = round(sum(search_times), 3)
        metrics["disk_backed_repeated_search_cpu_seconds"] = round(
            search_after.get("cpu_seconds", 0) - search_before.get("cpu_seconds", 0), 3)
        for key in ("rchar", "wchar", "read_bytes", "write_bytes"):
            metrics["disk_backed_repeated_search_" + key + "_delta_bytes"] = max(
                0, search_after.get(key, 0) - search_before.get(key, 0))
        check(search_after.get("cpu_seconds", 0) > search_before.get("cpu_seconds", 0),
              "repeated disk-backed searches perform measurable CPU work")
        check(search_after.get("rchar", 0) > search_before.get("rchar", 0),
              "repeated disk-backed searches read catalog data")
        memory_after_search = search_after
        metrics["disk_backed_rss_after_search_bytes"] = memory_after_search.get("VmRSS", 0)
        metrics["disk_backed_rss_high_water_after_search_bytes"] = memory_after_search.get("VmHWM", 0)
        check(memory_after_search.get("VmHWM", 0) < 256 * MIB,
              "disk-backed startup and bounded search stay below 256 MiB RSS high-water")
        restarted_list = next(x for x in subscriber.lists() if x["pubkey"] == pubkey)
        check(restarted_list["records"] == MOVIE_RECORDS,
              "all selected records remain indexed after restart")
        check(get_raw(subscriber, poster_path)[1] == poster
              and get_raw(subscriber, description_path)[1] == description,
              "description and poster remain available offline after restart")
        metrics["rss_before_restart_bytes"] = memory_before_restart.get("VmRSS", 0)
        metrics["rss_high_water_before_restart_bytes"] = memory_before_restart.get("VmHWM", 0)
        metrics["rss_after_restart_bytes"] = memory_after_restart.get("VmRSS", 0)
        metrics["rss_high_water_after_restart_bytes"] = memory_after_restart.get("VmHWM", 0)
        metrics["profile"] = "100k selected records + 512 unselected records; restart with CacheListsInMemory=false"
        metrics["record_segments"] = len(movie_segments) + len(series_segments)
        metrics["record_budget_bytes"] = RECORD_BUDGET
        metrics["media_budget_bytes"] = MEDIA_BUDGET
        metrics["cache_budget_bytes"] = CACHE_BUDGET
        metrics["publisher_disk_bytes_final"] = tree_bytes(publisher_dir)
        metrics["subscriber_disk_bytes_final"] = tree_bytes(subscriber_dir)
        print("MESH_SCALE_METRICS " + json.dumps(metrics, sort_keys=True), flush=True)
        summary = metrics_summary(metrics)
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as stream:
                stream.write(summary)
        print("PASS MediaMesh large-catalog resource profile", flush=True)
    except Exception:
        for node in nodes:
            try:
                log = Path(node.data) / "stdout.log"
                if log.exists():
                    print(f"---- {Path(node.data).name} daemon log ----", flush=True)
                    print(log.read_text(errors="replace")[-10000:], flush=True)
            except Exception:
                pass
        raise
    finally:
        for node in nodes:
            try:
                node.stop()
            except Exception:
                pass
        if not os.environ.get("KEEP"):
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
