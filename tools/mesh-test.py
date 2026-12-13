#!/usr/bin/env python3
"""MediaMesh lists, the local half: a list published on one node, taken by another, searched.

    tools/mesh-test.py build-linux/src/app/p2playd

Checks: a list made (its key on the node); records checked (a bad one refused) and released
as signed versions; the search (words in any case, Cyrillic too, a tag filter) with a
torrs:// link a result; a removal in a later version; another node takes the version
directory: the signature, the segment hashes and seq checked (tampered copies refused, an
older version refused); the list kept after a restart, dropped by hand.
"""

import importlib.util
import json
import os
import shutil
import socket
import sys
import tempfile
import urllib.parse
import urllib.request

spec = importlib.util.spec_from_file_location("test_utils", os.path.join(os.path.dirname(__file__), "test_utils.py"))
ct = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ct)
check = ct.check


def rejected_from_headers(path, content_length, token=None):
    parsed = urllib.parse.urlsplit(ct.BASE)
    headers = [
        f"POST {path} HTTP/1.1",
        f"Host: {parsed.netloc}",
        f"Content-Length: {content_length}",
        "Content-Type: application/x-ndjson",
        "Connection: close",
    ]
    if token:
        headers.append("Authorization: Bearer " + token)
    with socket.create_connection((parsed.hostname, parsed.port), timeout=5) as conn:
        conn.settimeout(5)
        conn.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
        response = conn.recv(1024)
    return response.split(b"\r\n", 1)[0].endswith(b"413 Payload Too Large")


def large_replacement_body():
    marker = "x" * 117
    base = {"title": "Large upload probe", "tags": ["category:" + marker] * 64, "trackers": ["udp://" + "x" * 470] * 64}
    sample = json.dumps({"ih": "0" * 40, **base}, separators=(",", ":")).encode("utf-8")
    check(len(sample) < 64 * 1024, "large replacement fixture respects the per-record limit")
    count = (16 * 1024 * 1024 // (len(sample) + 1)) + 1
    body = b"".join(
        (json.dumps({"ih": f"{i + 1:040x}", **base}, separators=(",", ":")) + "\n").encode("utf-8")
        for i in range(count)
    )
    check(16 * 1024 * 1024 < len(body) <= 256 * 1024 * 1024,
          "large replacement fixture is above the default cap and within the catalog cap")
    return body, count


def call(path, body=None, method=None, raw=None, content_type=None):

    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    url = ct.BASE + urllib.parse.quote(path, safe="/?=&,%")
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data is not None else "GET"))
    req.add_header("Authorization", "Bearer " + ct.OWNER_TOKEN)
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


IH1, IH2, IH3 = "a" * 40, "b" * 40, "c" * 64
RECORDS = "\n".join(json.dumps(r, ensure_ascii=False) for r in [
    {"ih": IH1, "title": "Сериал Тест S01 1080p", "size": 1234567, "tags": ["category:tv", "category:WEB-DL"], "trackers": ["udp://t.example:1337"]},
    {"ih": IH2.upper(), "title": "Some Movie (2024)", "files": 3, "date": 1700000000, "tags": ["category:movie"]},
    {"ih": IH3, "title": "Ёлки — v2 only"},
])


def main():
    daemon = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "build-linux/src/app/p2playd")
    root = tempfile.mkdtemp(prefix="p2play-mesh-")
    a, b = os.path.join(root, "a"), os.path.join(root, "b")
    os.makedirs(a)
    os.makedirs(b)
    proc = None
    try:
        # Catalog records are always disk-backed. The retired setting must not
        # appear in the API, and a legacy true value must be discarded on startup.
        defaults = os.path.join(root, "defaults")
        os.makedirs(defaults)
        with open(os.path.join(defaults, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"DisableDHT": True, "DisableMeshDirectory": True,
                       "DisableUPNP": True, "EnableLPD": False}, f)
        default_proc = ct.start_daemon(daemon, defaults)
        try:
            status, configured = call("/api/v1/settings")
            check(status == 200 and "CacheListsInMemory" not in configured.get("settings", {}),
                  "fresh Linux server does not expose a catalog RAM-cache setting")
        finally:
            ct.stop_daemon(default_proc)

        legacy = os.path.join(root, "legacy")
        os.makedirs(legacy)
        legacy_settings = os.path.join(legacy, "settings.json")
        with open(legacy_settings, "w", encoding="utf-8") as f:
            json.dump({"DisableDHT": True, "DisableMeshDirectory": True,
                       "DisableUPNP": True, "EnableLPD": False,
                       "CacheListsInMemory": True}, f)
        legacy_proc = ct.start_daemon(daemon, legacy)
        try:
            status, configured = call("/api/v1/settings")
            check(status == 200 and "CacheListsInMemory" not in configured.get("settings", {}),
                  "legacy CacheListsInMemory=true cannot enable a RAM-backed index")
            with open(legacy_settings, "r", encoding="utf-8") as f:
                saved = json.load(f)
            check("CacheListsInMemory" not in saved,
                  "legacy CacheListsInMemory value is removed from persisted settings")
        finally:
            ct.stop_daemon(legacy_proc)

        # This test covers local catalog APIs and manual import only. Keep its
        # nodes outside public DHT and the directory rendezvous. The record index
        # is disk-backed unconditionally; no opt-in config is needed.
        for data in (a, b):
            with open(os.path.join(data, "settings.json"), "w") as f:
                json.dump({"DisableDHT": True, "DisableMeshDirectory": True,
                       "DisableUPNP": True, "EnableLPD": False}, f)
        proc = ct.start_daemon(daemon, a)
        check(call("/api/v1/lists")[1]["lists"] == [], "fresh server has no catalog lists")
        check(call("/api/v1/catalog/search?q=anything")[1]["results"] == [], "search is empty before a list is added")
        status, out = call("/api/v1/publish", {"name": "Test 0 list", "description": "for the test"})
        pk = out.get("pubkey", "")
        check(status == 201 and len(pk) == 64 and os.path.exists(os.path.join(a, "keys", pk + ".seed")), "a list made, its key kept")
        too_large = 16 * 1024 * 1024 + 1
        check(rejected_from_headers("/api/v1/auth/login", too_large),
              "ordinary unauthenticated API routes retain the 16 MiB request cap")
        check(rejected_from_headers(f"/api/v1/publish/{pk}/replace", too_large),
              "unauthenticated catalog replacement does not receive an elevated body cap")
        unknown_key = "f" * 64
        check(rejected_from_headers(f"/api/v1/publish/{unknown_key}/replace", too_large, ct.OWNER_TOKEN),
              "a non-owned catalog key does not receive an elevated body cap")
        check(rejected_from_headers(f"/api/v1/publish/{pk}/release", too_large, ct.OWNER_TOKEN),
              "other authorized publish routes retain the 16 MiB request cap")
        status, child = call("/api/v1/publish", {"name": "Child 0 list"})
        child_pk = child.get("pubkey", "")
        status, meta = call("/api/v1/publish", {"name": "Meta list", "type": "meta"})
        meta_pk = meta.get("pubkey", "")
        check(status == 201 and len(child_pk) == 64 and len(meta_pk) == 64, "child and meta lists created")
        bad_annotation = call(f"/api/v1/publish/{meta_pk}/meta", {
            "items": [{"pubkey": child_pk, "annotation": "bad" + chr(0) + "annotation", "enabled": True}]
        })
        check(bad_annotation[0] == 400, "a meta-list annotation containing NUL is rejected")
        good_annotation = call(f"/api/v1/publish/{meta_pk}/meta", {
            "items": [{"pubkey": child_pk, "annotation": "Version 0", "enabled": True}]
        })
        check(good_annotation[0] == 200, "a meta-list annotation containing digit zero is accepted")
        status, out = call(f"/api/v1/publish/{pk}/records", raw=b'{"ih": "xyz", "title": "bad"}\n')
        check(status == 400 and "line 1" in out["error"], "a bad record refused")
        status, out = call(f"/api/v1/publish/{pk}/records", raw=RECORDS.encode())
        check(status == 200 and out["count"] == 3 and out["pending"] == 3, "records waiting")
        status, out = call(f"/api/v1/publish/{pk}/release", {})
        if not (status == 200 and out.get("seq") == 1 and out.get("records") == 3):
            print(f"DEBUG version 1 release: HTTP {status}, body={out!r}", flush=True)
            try:
                with open(os.path.join(a, "stdout.log"), encoding="utf-8", errors="replace") as log:
                    print("DEBUG daemon log tail:\\n" + log.read()[-6000:], flush=True)
            except OSError:
                pass
        check(status == 200 and out.get("seq") == 1 and out.get("records") == 3, "version 1 released")
        first_status = call(f"/api/v1/lists/{pk}/status")[1]
        check(first_status.get("records") == 3 and first_status.get("total_records") == 3,
              "signed manifest reports the exact live record total")
        check(call(f"/api/v1/publish/{pk}/release", {})[0] == 400, "nothing to release")

        res = call("/api/v1/catalog/search?q=" + urllib.parse.quote("сериал 1080P"))[1]["results"]
        check([r["hash"] for r in res] == [IH1] and res[0]["torrs"].startswith("torrs://") and res[0]["lists"] == [pk],
              "search: Cyrillic in another case, a torrs:// link")
        res = call("/api/v1/catalog/search?q=" + urllib.parse.quote("сериал WEB-DL"))[1]["results"]
        check([r["hash"] for r in res] == [IH1],
              "multi-keyword search: terms can match the title and tags")
        res = call("/api/v1/catalog/search?q=" + urllib.parse.quote("сериал 4K"))[1]["results"]
        check(res == [], "multi-keyword search requires every query term to match")
        scoped = call("/api/v1/catalog/search?q=" + urllib.parse.quote("сериал") + "&lists=" + pk)[1]["results"]
        check([r["hash"] for r in scoped] == [IH1], "search scoped to a selected catalog list")
        scoped = call("/api/v1/catalog/search?q=" + urllib.parse.quote("сериал") + "&lists=" + pk + "," + "f" * 64)[1]["results"]
        check([r["hash"] for r in scoped] == [IH1], "search scoped to any of several selected lists")
        check(call("/api/v1/catalog/search?q=" + urllib.parse.quote("сериал") + "&lists=" + "f" * 64)[1]["results"] == [],
              "an unknown selected list does not broaden the search");
        res = call("/api/v1/catalog/search?q=" + urllib.parse.quote("елки"))[1]["results"]
        check([r["hash"] for r in res] == [IH3] and "torrs" not in res[0], "search: ё as е; no torrs:// for a v2-only hash")
        res = call("/api/v1/catalog/search?q=&tag=MOVIE")[1]["results"]
        check([r["hash"] for r in res] == [IH2], "search: a tag, hashes in lower case")
        status, rec = call(f"/api/v1/catalog/{IH1}")
        check(status == 200 and rec["size"] == 1234567 and rec["sources"][0]["name"] == "Test 0 list", "a record and its list")

        call(f"/api/v1/publish/{pk}/records", raw=json.dumps({"del": IH2}).encode())
        status, out = call(f"/api/v1/publish/{pk}/release", {})
        second_status = call(f"/api/v1/lists/{pk}/status")[1]
        check(status == 200 and out["seq"] == 2 and out["records"] == 2
              and second_status.get("records") == 2 and second_status.get("total_records") == 2
              and call("/api/v1/catalog/search?q=movie")[1]["results"] == [], "version 2: a removal updates the signed live count")

        replacement = json.dumps({
            "ih": IH1, "title": "Curated Catalog Entry", "date": 1700000100,
            "tags": ["category:clean"],
        }, ensure_ascii=False) + "\n"
        status, out = call(f"/api/v1/publish/{pk}/replace", raw=replacement.encode())
        third_status = call(f"/api/v1/lists/{pk}/status")[1]
        check(status == 200 and out["seq"] == 3 and out["records"] == 1
              and out["input_records"] == 1 and third_status.get("records") == 1
              and third_status.get("total_records") == 1, "version 3: replacement resets signed live counts")
        check([r["hash"] for r in call("/api/v1/catalog/search?q=curated")[1]["results"]] == [IH1]
              and call("/api/v1/catalog/search?q=" + urllib.parse.quote("елки"))[1]["results"] == []
              and call("/api/v1/catalog/search?q=сериал")[1]["results"] == [],
              "replacement keeps included row and removes omitted rows")
        check(call(f"/api/v1/publish/{pk}/status")[1]["pubkey"] == pk,
              "replacement preserves the original public key")
        src = os.path.join(root, "published-v3")
        shutil.copytree(os.path.join(a, "lists", pk), src)

        large_body, large_count = large_replacement_body()
        status, out = call(f"/api/v1/publish/{pk}/replace", raw=large_body,
                           content_type="application/x-ndjson")
        large_status = call(f"/api/v1/lists/{pk}/status")[1]
        check(status == 200 and out["seq"] == 4 and out["records"] == large_count
              and out["input_records"] == large_count
              and large_status.get("total_records") == large_count,
              "large replacement publishes its exact live-record total without a second index")
        check(call(f"/api/v1/publish/{pk}/status")[1]["seq"] == 4,
              "large replacement is committed under the existing list key")

        status, out = call(f"/api/v1/publish/{pk}/replace", raw=b"")
        check(status == 200 and out["seq"] == 5 and out["records"] == 0
              and out["input_records"] == 0
              and call("/api/v1/catalog/search?q=large")[1]["results"] == [],
              "empty replacement clears the catalog after a large upload")

        ct.stop_daemon(proc)
        proc = None

        # another node takes the saved non-empty version 3
        proc = ct.start_daemon(daemon, b)
        bad = os.path.join(root, "bad")
        shutil.copytree(src, bad)
        record_segments = [x for x in os.listdir(os.path.join(bad, "records")) if x.endswith(".z")]
        check(len(record_segments) == 1, "replacement produced one fresh immutable record segment")
        with open(os.path.join(bad, "records", record_segments[0]), "r+b") as f:
            f.seek(10)
            byte = f.read(1)
            f.seek(10)
            f.write(bytes([byte[0] ^ 1]))
        status, out = call("/api/v1/lists/import", {"dir": bad})
        check(status == 400 and "hash mismatch" in out["error"], "a tampered segment refused")
        shutil.rmtree(bad)
        shutil.copytree(src, bad)
        manifest = open(os.path.join(bad, "manifest.ben"), "rb").read()
        open(os.path.join(bad, "manifest.ben"), "wb").write(manifest.replace(b"4:name11:Test 0 list", b"4:name11:Evil list 0"))
        status, out = call("/api/v1/lists/import", {"dir": bad})
        check(status == 400 and "signature" in out["error"], "a tampered manifest refused")
        status, _ = call("/api/v1/lists/import", {"dir": src})
        lists = call("/api/v1/lists")[1]["lists"]
        imported_status = call(f"/api/v1/lists/{pk}/status")[1]
        check(status == 200 and len(lists) == 1 and lists[0]["seq"] == 3 and not lists[0]["own"]
              and imported_status.get("records") == 1 and imported_status.get("total_records") == 1,
              "the signed record total survives import on another node")
        check(call("/api/v1/lists/import", {"dir": src})[0] == 400, "the same version again refused")
        check([r["hash"] for r in call("/api/v1/catalog/search?q=curated")[1]["results"]] == [IH1], "searched on the other node")
        ct.stop_daemon(proc)
        proc = ct.start_daemon(daemon, b)
        check(len(call("/api/v1/lists")[1]["lists"]) == 1, "kept after a restart")
        check(call(f"/api/v1/publish/{pk}/status")[0] == 404, "no publishing without the key")
        check(call(f"/api/v1/lists/{pk}", method="DELETE")[0] == 200 and call("/api/v1/lists")[1]["lists"] == []
              and call("/api/v1/catalog/search?q=" + urllib.parse.quote("тест"))[1]["results"] == [], "the list dropped")
        print("PASS")
    finally:
        if proc:
            proc.terminate()
            proc.wait(timeout=20)
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
