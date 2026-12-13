#!/usr/bin/env python3
"""MediaMesh propagation over a private three-node DHT and a late fourth node.

    tools/meshnet-test.py build-linux/src/app/p2playd

A publishes a signed catalog; B subscribes, verifies it and seeds its version.
C remains discovery-only. A then exits. D is started only after A is offline,
bootstraps through B, subscribes without peer hints and must receive and verify
the catalog contents from B, the only remaining version-torrent holder.
"""

import base64
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

spec = importlib.util.spec_from_file_location("test_utils", os.path.join(os.path.dirname(__file__), "test_utils.py"))
ct = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ct)
check = ct.check

# A publishes, B becomes the first independent holder, C is discovery-only,
# and D is deliberately started only after A has gone offline.
NODES = {
    "a": (8193, 6931),
    "b": (8194, 6932),
    "c": (8195, 6933),
    "d": (8196, 6934),
}


def local_ip():
    """The runner's private interface address used only by this test's DHT nodes."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 53))
        address = s.getsockname()[0]
    finally:
        s.close()
    if not (address.startswith("10.") or address.startswith("192.168.") or
            any(address.startswith(f"172.{n}.") for n in range(16, 32))):
        raise RuntimeError(f"refusing non-private CI DHT address: {address}")
    return address


def call(node, path, body=None, method=None, raw=None):
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    req = urllib.request.Request(f"http://127.0.0.1:{NODES[node][0]}" + path, data=data,
                                 method=method or ("POST" if data is not None else "GET"))
    req.add_header("Authorization", "Bearer " + ct.OWNER_TOKEN)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def start(daemon, root, node, bootstrap_nodes=None):
    http, bt = NODES[node]
    bootstrap_nodes = (
        tuple(bootstrap_nodes) if bootstrap_nodes is not None
        else tuple(n for n in NODES if n != node)
    )
    others = ",".join(f"{local_ip()}:{NODES[peer][1]}" for peer in bootstrap_nodes)
    data = os.path.join(root, node)
    os.makedirs(data, exist_ok=True)
    with open(os.path.join(data, "settings.json"), "w") as f:
        # The DHT bootstrap list is exactly the other test daemons on this runner.
        # Keep the directory protocol enabled for KNOWN gossip, but never join the
        # public DHT, use LSD, or ask UPnP to expose this synthetic catalog.
        json.dump({"PeersListenPort": bt, "P2PDhtBootstrap": others,
                   "AllowPrivateDhtNodes": True, "EnableLPD": False,
                   "DisableUPNP": True, "ForceEncrypt": True,
                   "P2PCatalogOnly": node == "c"}, f)
    with open(os.path.join(data, "auth.json"), "w") as f:
        json.dump({"users": [{"username": "owner", "password": ct.OWNER_PASSWORD, "api_token": ct.OWNER_TOKEN}]}, f)
    log = open(os.path.join(data, "stdout.log"), "a")
    proc = subprocess.Popen([daemon, "--data", data, "--port", str(http)], stdout=log, stderr=subprocess.STDOUT)
    for _ in range(100):
        try:
            if call(node, "/api/v1/system/ping")[0] == 200:
                return proc
        except Exception:
            pass
        time.sleep(0.1)
    raise RuntimeError("p2playd did not start")


def wait(what, cond, seconds=90):
    end = time.time() + seconds
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(1)
    return None


def search_snapshot(node, pubkey, pubkey2, label):
    """Return exact catalog result sets and signed-shard state for a query matrix."""
    shard_snapshot = {}
    for list_key in (pubkey, pubkey2):
        status, payload = call(node, f"/api/v1/lists/{list_key}/files")
        files = payload.get("files", []) if isinstance(payload, dict) else []
        record_files = [item for item in files if item.get("kind") == "records"]
        check(status == 200 and bool(record_files),
              f"{label}: list {list_key[:8]} exposes signed record shards")
        missing = [item.get("path") for item in record_files
                   if not item.get("selected") or not item.get("present")]
        check(not missing,
              f"{label}: list {list_key[:8]} has every record shard selected and present "
              f"(missing={missing})")
        shard_snapshot[list_key] = sorted(
            (item.get("path"), item.get("sha256"), item.get("bytes"),
             item.get("records"), item.get("shard"))
            for item in record_files
        )
    cases = (
        ("Latin case folding", {"q": "REVISED"}, ["d" * 40]),
        ("Cyrillic case folding and title/tag matching",
         {"q": "СЕРИАЛ web-dl"}, ["f" * 40]),
        ("ё/е normalization in tags", {"q": "елки"}, ["f" * 40]),
        ("all query terms are required", {"q": "сериал 4K"}, []),
        ("case-insensitive tag filter", {"tag": "MOVIE"}, ["d" * 40, "a" * 40, "b" * 40]),
        ("ordinary tag remains searchable", {"tag": "tt12"}, ["e" * 40]),
        ("secondary-list tag remains searchable", {"tag": "secondary"}, ["b" * 40]),
        ("removed typed ID is absent", {"tag": "id:imdb:tt12"}, []),
        ("primary-list scope", {"q": "second", "lists": pubkey}, ["e" * 40]),
        ("secondary-list scope", {"q": "second", "lists": pubkey2}, ["b" * 40]),
        ("both-list scope", {"q": "second", "lists": pubkey + "," + pubkey2},
         ["e" * 40, "b" * 40]),
        ("both lists plus unknown list", {"q": "second", "lists": pubkey + "," + pubkey2 + "," + "f" * 64},
         ["e" * 40, "b" * 40]),
        ("unknown-list scope does not broaden search",
         {"q": "second", "lists": "f" * 64}, []),
    )
    snapshot = {}
    for case, params, expected in cases:
        query = urllib.parse.urlencode({**params, "limit": 500})
        status, payload = call(node, "/api/v1/catalog/search?" + query)
        check(status == 200 and isinstance(payload, dict)
              and isinstance(payload.get("results"), list),
              f"{label}: {case} responds with a result array")
        rows = payload["results"]
        hashes = [row.get("hash", row.get("ih")) for row in rows]
        check(all(isinstance(value, str) and value for value in hashes)
              and len(hashes) == len(set(hashes)),
              f"{label}: {case} returns unique infohashes")
        actual = sorted(hashes)
        check(actual == sorted(expected),
              f"{label}: {case} expected {sorted(expected)}, got {actual}")
        snapshot[case] = actual
    snapshot["__record_shards__"] = shard_snapshot
    return snapshot


def main():
    daemon = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "build-linux/src/app/p2playd")
    root = tempfile.mkdtemp(prefix="p2play-meshnet-")
    procs = []
    try:
        publisher_proc = start(daemon, root, "a")
        procs.append(publisher_proc)
        procs.append(start(daemon, root, "b"))
        procs.append(start(daemon, root, "c"))
        pk = call("a", "/api/v1/publish", {"name": "Net list"})[1]["pubkey"]
        call("a", f"/api/v1/publish/{pk}/records",
             raw=json.dumps({"ih": "d" * 40, "title": "Network Movie 2026",
                             "tags": ["category:movie", "id:imdb:tt12", "id:kinopoisk:77",
                                      "id:newservice:path-segment"]}).encode())
        status, out = call("a", f"/api/v1/publish/{pk}/release", {})
        check(status == 200 and out["net"]["seeding"] and len(out["net"].get("version_ih", "")) == 64,
              "A: version 1 seeded as a v2 torrent")
        time.sleep(3)  # the DHT nodes find each other, A's pointer put

        status, _ = call("b", f"/api/v1/lists/{pk}", {})
        check(status == 202, "B: subscribing by the key")
        # Wait until B has fetched the DHT pointer and started the version-torrent
        # metadata request, then supply A's direct endpoint. This exercises the race
        # where directory peer hints arrive after a DHT-first fetch is already running.
        fetching = wait("B starts metadata fetch", lambda: (
            (state := call("b", f"/api/v1/lists/{pk}/status")[1]).get("net", {}).get("fetching")
        ))
        check(bool(fetching), "B: DHT pointer starts metadata fetch")
        hint = f"{local_ip()}:{NODES['a'][1]}"
        status, _ = call("b", f"/api/v1/lists/{pk}", {"peers": [hint]})
        check(status == 202, "B: late publisher peer hint accepted")
        got = wait("B takes version 1", lambda: [l for l in call("b", "/api/v1/lists")[1]["lists"] if l["seq"] == 1 and l["net"].get("records_ready")])
        if not got:
            print(open(os.path.join(root, "b", "p2play.log")).read()[-3000:])
        check(bool(got) and not got[0]["own"], "B: version 1 from the DHT pointer and A's seed")
        subscriber_log = open(os.path.join(root, "b", "p2play.log")).read()
        check("added 1 peer hints to version 1 already in flight" in subscriber_log,
              "B: late peer hint is connected to the active metadata fetch")
        res = call("b", "/api/v1/catalog/search?q=network")[1]["results"]
        check([r["hash"] for r in res] == ["d" * 40], "B: the list searched")
        imdb = call("b", "/api/v1/catalog/search?tag=tt12")[1]["results"]
        kinopoisk = call("b", "/api/v1/catalog/search?tag=77")[1]["results"]
        check([r["hash"] for r in imdb] == ["d" * 40],
              "B: transferred short IMDb ID remains searchable as a typed tag")
        check([r["hash"] for r in kinopoisk] == ["d" * 40],
              "B: transferred numeric Kinopoisk ID remains searchable")
        canonical_imdb = call("b", "/api/v1/catalog/search?tag=id:imdb:tt12")[1]["results"]
        canonical_kp = call("b", "/api/v1/catalog/search?tag=id:kinopoisk:77")[1]["results"]
        check([r["hash"] for r in canonical_imdb] == ["d" * 40],
              "B: explicit typed IMDb query works after peer transfer")
        check([r["hash"] for r in canonical_kp] == ["d" * 40],
              "B: explicit typed Kinopoisk query works after peer transfer")
        current_tags = set(call("b", "/api/v1/catalog/tags")[1]["tags"])
        check({"category:movie", "id:imdb:tt12", "id:kinopoisk:77",
               "id:newservice:path-segment"}.issubset(current_tags),
              "B: tag enumeration sees opaque typed tags without altering them")
        details = call("b", "/api/v1/catalog/" + "d" * 40)[1]
        check("id:newservice:path-segment" in details.get("tags", []),
              "B: future provider tags with unknown value syntax survive peer transfer unchanged")
        check(wait("B seeds", lambda: call("b", "/api/v1/lists")[1]["lists"][0]["net"]["seeding"], 20), "B: seeding it")
        b_records_dir = os.path.join(root, "b", "lists", pk, "records")
        old_segments = [name for name in os.listdir(b_records_dir) if name.endswith(".z")]
        check(len(old_segments) == 1, "B: keeps the first immutable record segment locally")

        update_batch = "\n".join((
            json.dumps({"ih": "d" * 40, "title": "Revised Film", "tags": ["category:movie"]}),
            json.dumps({"ih": "e" * 40, "title": "Second Film", "tags": ["category:tt12"]}),
            json.dumps({"ih": "f" * 40, "title": "Сериал Тест S01 1080p",
                        "tags": ["category:tv", "category:WEB-DL", "category:Ёлки"]}, ensure_ascii=False),
            json.dumps({"ih": "a" * 40, "title": "Some Movie (2024)", "tags": ["category:MOVIE"]}),
        )) + "\n"
        pending_status, pending_result = call(
            "a", f"/api/v1/publish/{pk}/records", raw=update_batch.encode()
        )
        check(pending_status == 200 and pending_result.get("count") == 4,
              f"A: all four version-2 records accepted ({pending_status}: {pending_result})")
        release_status, release_result = call("a", f"/api/v1/publish/{pk}/release", {})
        check(release_status == 200 and release_result.get("seq") == 2,
              f"A: version 2 released ({release_status}: {release_result})")
        time.sleep(2)
        call("b", f"/api/v1/lists/{pk}", {})
        got = wait("B takes version 2", lambda: [l for l in call("b", "/api/v1/lists")[1]["lists"] if l["seq"] == 2 and l["net"].get("records_ready")])
        check(bool(got) and call("b", "/api/v1/catalog/search?q=second")[1]["results"] != [], "B: version 2 taken")
        revised = call("b", "/api/v1/catalog/search?q=revised")[1]["results"]
        check([r["hash"] for r in revised] == ["d" * 40],
              "B: later segment fully replaces the prior record with the same infohash")
        check(call("b", "/api/v1/catalog/search?q=network")[1]["results"] == [],
              "B: fields omitted from a replacement are not implicitly retained")
        bare_after_category = call("b", "/api/v1/catalog/search?tag=tt12")[1]["results"]
        explicit_after_category = call("b", "/api/v1/catalog/search?tag=id:imdb:tt12")[1]["results"]
        check([r["hash"] for r in bare_after_category] == ["e" * 40],
              "B: ordinary category tt12 takes priority over an IMDb ID in the same scope")
        check(explicit_after_category == [],
              "B: explicit IMDb ID query does not match the record after its ID was removed")
        current_tags = set(call("b", "/api/v1/catalog/tags")[1]["tags"])
        check("category:tt12" in current_tags and "id:imdb:tt12" not in current_tags
              and "id:kinopoisk:77" not in current_tags
              and "id:newservice:path-segment" not in current_tags,
              "B: tag enumeration reflects latest records without stale tags")
        with open(os.path.join(root, "b", "p2play.log"), encoding="utf-8") as log_file:
            b_log = log_file.read()
        check("preloaded_cached_record_segments=1" in b_log,
              "B: reuses the previously held immutable segment for the newer version")

        # A second signed list deliberately overlaps one infohash with the
        # first and adds one unique record. This models a library assembled
        # from multiple lists and makes cross-list de-duplication observable.
        pk2_status, pk2_out = call("a", "/api/v1/publish", {"name": "Second Net list"})
        pk2 = pk2_out.get("pubkey", "") if isinstance(pk2_out, dict) else ""
        check(pk2_status == 201 and len(pk2) == 64, "A: second signed list created")
        second_list_records = "\n".join((
            json.dumps({"ih": "d" * 40, "title": "Revised Film", "tags": ["category:movie"]}),
            json.dumps({"ih": "b" * 40, "title": "Second List Film",
                        "tags": ["category:MOVIE", "category:secondary"]}),
        )) + "\n"
        pk2_pending_status, pk2_pending_result = call(
            "a", f"/api/v1/publish/{pk2}/records", raw=second_list_records.encode()
        )
        check(pk2_pending_status == 200 and pk2_pending_result.get("count") == 2,
              f"A: both second-list records accepted ({pk2_pending_status}: {pk2_pending_result})")
        pk2_status, pk2_release = call("a", f"/api/v1/publish/{pk2}/release", {})
        check(pk2_status == 200 and pk2_release.get("seq") == 1
              and pk2_release.get("net", {}).get("seeding"),
              "A: second list version 1 seeded")

        time.sleep(2)
        status, _ = call("b", f"/api/v1/lists/{pk2}", {})
        check(status == 202, "B: subscribes to the second list")
        pk2_fetching = wait("B starts second-list metadata fetch", lambda:
                            call("b", f"/api/v1/lists/{pk2}/status")[1].get("net", {}).get("fetching"))
        check(bool(pk2_fetching), "B: second list metadata fetch starts")
        status, _ = call("b", f"/api/v1/lists/{pk2}", {"peers": [hint]})
        check(status == 202, "B: second-list publisher peer hint accepted")
        got2 = wait("B takes the second list", lambda:
                    next((item for item in call("b", "/api/v1/lists")[1]["lists"]
                          if item.get("pubkey") == pk2 and item.get("seq") == 1
                          and item.get("net", {}).get("records_ready")), None))
        check(bool(got2) and not got2.get("own"), "B: verifies the second list")
        check(wait("B seeds the second list", lambda:
                   next((item for item in call("b", "/api/v1/lists")[1]["lists"]
                         if item.get("pubkey") == pk2 and item.get("net", {}).get("seeding")), None), 20),
              "B: second list becomes a verified holder")

        # Compare the exact same query matrix on the publisher and first
        # independent holder before A exits. Expected hash sets make this more
        # than a self-consistency check: both nodes must expose the full catalog.
        a_search = search_snapshot("a", pk, pk2, "A source")
        b_search = search_snapshot("b", pk, pk2, "B first holder")
        check(a_search == b_search,
              "A source and B first holder return identical exact search hash sets")
        shared = call("b", "/api/v1/catalog/search?q=REVISED&limit=500")[1]["results"]
        shared_row = next((row for row in shared if row.get("hash") == "d" * 40), None)
        check(len(shared) == 1 and shared_row is not None
              and set(shared_row.get("lists", [])) == {pk, pk2},
              "B: a shared infohash is de-duplicated with both list sources retained")

        # the directory swarm: C holds no list, learns of this one and of its holders
        # Directory peers form a graph, not a guaranteed full mesh. C can learn via
        # one neighbor's transitive KNOWN snapshot; only HAVE contributes to holders.
        found = wait("C learns of the list", lambda: [l for l in call("c", "/api/v1/lists/discover")[1]["lists"]
                                                       if l["pubkey"] == pk and l["seq"] == 2
                                                       and l.get("name") == "Net list" and l.get("known_by", 0) >= 1], 90)
        if not found:
            snapshot = call("c", "/api/v1/lists/discover")[1]
            print("C discovery snapshot:", json.dumps(snapshot, ensure_ascii=False))
            log_path = os.path.join(root, "c", "p2play.log")
            if os.path.exists(log_path):
                with open(log_path, encoding="utf-8") as f:
                    print("C p2play.log:", f.read()[-3000:])
        check(bool(found) and not found[0]["subscribed"],
              "C: signed list discovery without subscribing")
        check(found[0]["holders"] <= found[0]["known_by"],
              "C: HAVE holders are included in knowledge, KNOWN does not inflate popularity")
        check(not call("c", "/api/v1/lists")[1]["lists"],
              "C: discovery-only lookup does not import the version torrent")
        time.sleep(1)  # allow a background worker turn after pointer acceptance
        with open(os.path.join(root, "c", "p2play.log"), encoding="utf-8") as log_file:
            c_log = log_file.read()
        check(f"[Mesh] list {pk[:16]}: fetching manifest" not in c_log,
              "C: discovery-only lookup does not start a version-torrent fetch")
        check(call("c", "/api/v1/torrents")[0] == 404 and call("c", "/torrents", {"action": "list"})[0] == 404
              and call("c", "/api/v1/catalog/search?q=x")[0] == 200, "C, a catalog node: no streamer, the catalog")

        # Client 1 (B) must remain the only version-torrent holder after the
        # publisher exits. Start client 2 (D) only now, and give it B as its
        # sole bootstrap node. D receives no manually injected peer endpoints.
        publisher_proc.terminate()
        publisher_proc.wait(timeout=20)
        check(publisher_proc.poll() is not None,
              "A: publisher is fully offline before the late subscriber starts")

        b_latest = wait(
            "B remains the version-2 holder after A exits",
            lambda: next((item for item in call("b", "/api/v1/lists")[1]["lists"]
                          if item.get("pubkey") == pk and item.get("seq") == 2
                          and item.get("net", {}).get("records_ready")
                          and item.get("net", {}).get("seeding")), None),
            20,
        )
        check(bool(b_latest), "B: first subscriber remains a verified seeding holder")
        b2_latest = wait(
            "B remains the second-list holder after A exits",
            lambda: next((item for item in call("b", "/api/v1/lists")[1]["lists"]
                          if item.get("pubkey") == pk2 and item.get("seq") == 1
                          and item.get("net", {}).get("records_ready")
                          and item.get("net", {}).get("seeding")), None),
            20,
        )
        check(bool(b2_latest), "B: second list remains a verified seeding holder")

        # Capture B's cumulative payload upload before D exists. After A has exited,
        # B is the only node that still has the version torrent; C is discovery-only.
        b_status, b_snapshot = call("b", f"/api/v1/lists/{pk}/status")
        b_net_before = b_snapshot.get("net", {}) if isinstance(b_snapshot, dict) else {}
        b_uploaded_before = b_net_before.get("uploaded_payload_bytes")
        check(b_status == 200 and b_net_before.get("seeding")
              and isinstance(b_uploaded_before, int) and b_uploaded_before >= 0,
              "B: read the primary version-torrent upload counter before D starts")
        b2_status, b2_snapshot = call("b", f"/api/v1/lists/{pk2}/status")
        b2_net_before = b2_snapshot.get("net", {}) if isinstance(b2_snapshot, dict) else {}
        b2_uploaded_before = b2_net_before.get("uploaded_payload_bytes")
        check(b2_status == 200 and b2_net_before.get("seeding")
              and isinstance(b2_uploaded_before, int) and b2_uploaded_before >= 0,
              "B: read the second-list version-torrent upload counter before D starts")

        late_proc = start(daemon, root, "d", bootstrap_nodes=("b",))
        procs.append(late_proc)
        time.sleep(2)
        status, _ = call("d", f"/api/v1/lists/{pk}", {})
        check(status == 202, "D: late client subscribes after A is offline, without peer hints")

        d_latest = wait(
            "D receives and verifies version 2 from the remaining holder",
            lambda: next((item for item in call("d", "/api/v1/lists")[1]["lists"]
                          if item.get("pubkey") == pk and item.get("seq") == 2
                          and item.get("net", {}).get("records_ready")), None),
            90,
        )
        if not d_latest:
            try:
                status, snapshot = call("d", f"/api/v1/lists/{pk}/status")
                print("D late-subscriber status:", status, json.dumps(snapshot, ensure_ascii=False))
            except Exception as diagnostic_error:
                print("D late-subscriber status unavailable:", diagnostic_error)
            log_path = os.path.join(root, "d", "p2play.log")
            if os.path.exists(log_path):
                with open(log_path, encoding="utf-8") as f:
                    print("D late-subscriber p2play.log:", f.read()[-6000:])
        check(bool(d_latest) and not d_latest.get("own"),
              "D: receives the signed catalog as a non-owner after A has exited")
        check(d_latest.get("net", {}).get("version_ih")
              == b_latest.get("net", {}).get("version_ih"),
              "D: receives the exact immutable version held by B")

        def current_b_upload():
            status, snapshot = call("b", f"/api/v1/lists/{pk}/status")
            net = snapshot.get("net", {}) if isinstance(snapshot, dict) else {}
            value = net.get("uploaded_payload_bytes")
            return value if status == 200 and isinstance(value, int) and value > b_uploaded_before else None

        b_upload_after = wait(
            "B uploads version-torrent payload while D subscribes after A is offline",
            current_b_upload,
            20,
        )
        check(b_upload_after is not None,
              "B: served actual primary version-torrent payload after publisher shutdown "
              f"({b_upload_after - b_uploaded_before if b_upload_after is not None else 0} new bytes)")

        status, _ = call("d", f"/api/v1/lists/{pk2}", {})
        check(status == 202, "D: subscribes to the second list after A is offline")
        d2_latest = wait(
            "D receives and verifies the second list from B",
            lambda: next((item for item in call("d", "/api/v1/lists")[1]["lists"]
                          if item.get("pubkey") == pk2 and item.get("seq") == 1
                          and item.get("net", {}).get("records_ready")), None),
            90,
        )
        check(bool(d2_latest) and not d2_latest.get("own"),
              "D: receives the second signed list as a non-owner")
        check(d2_latest.get("net", {}).get("version_ih")
              == b2_latest.get("net", {}).get("version_ih"),
              "D: receives the exact immutable second-list version held by B")

        def current_b2_upload():
            status, snapshot = call("b", f"/api/v1/lists/{pk2}/status")
            net = snapshot.get("net", {}) if isinstance(snapshot, dict) else {}
            value = net.get("uploaded_payload_bytes")
            return value if status == 200 and isinstance(value, int) and value > b2_uploaded_before else None

        b2_upload_after = wait(
            "B uploads second-list version payload while D subscribes after A is offline",
            current_b2_upload,
            20,
        )
        check(b2_upload_after is not None,
              "B: served actual second-list payload after publisher shutdown "
              f"({b2_upload_after - b2_uploaded_before if b2_upload_after is not None else 0} new bytes)")

        d_second = call("d", "/api/v1/catalog/search?q=second")[1]["results"]
        d_second_hashes = sorted(item["hash"] for item in d_second)
        expected_d_second = sorted(["e" * 40, "b" * 40])
        check(d_second_hashes == expected_d_second,
              f"D: transferred records from both lists are searchable "
              f"(expected {expected_d_second}, got {d_second_hashes})")
        d_revised = call("d", "/api/v1/catalog/search?q=revised")[1]["results"]
        check([item["hash"] for item in d_revised] == ["d" * 40],
              "D: receives the complete latest record segment, not only the discovery pointer")
        d_old = call("d", "/api/v1/catalog/search?q=network")[1]["results"]
        check(d_old == [],
              "D: old version contents are not mistaken for the current catalog")
        d_tags = set(call("d", "/api/v1/catalog/tags")[1]["tags"])
        check({"category:movie", "category:tt12"}.issubset(d_tags)
              and "id:imdb:tt12" not in d_tags,
              "D: tags and replacements survive the second holder-to-late-client transfer")

        # The late subscriber must expose exactly the same complete search
        # result sets as both the publisher and first holder, not merely a few
        # spot-checked titles after metadata verification.
        d_search = search_snapshot("d", pk, pk2, "D late subscriber")
        check(b_search == d_search,
              "B first holder and D late subscriber return identical exact search hash sets")
        shared_d = call("d", "/api/v1/catalog/search?q=REVISED&limit=500")[1]["results"]
        shared_d_row = next((row for row in shared_d if row.get("hash") == "d" * 40), None)
        check(len(shared_d) == 1 and shared_d_row is not None
              and set(shared_d_row.get("lists", [])) == {pk, pk2},
              "D: shared infohash is de-duplicated with both list sources retained")

        d_seeding = wait(
            "D becomes the next version-torrent holder",
            lambda: next((item for item in call("d", "/api/v1/lists")[1]["lists"]
                          if item.get("pubkey") == pk and item.get("seq") == 2
                          and item.get("net", {}).get("seeding")), None),
            20,
        )
        check(bool(d_seeding), "D: verified late subscriber becomes a new holder")
        d2_seeding = next((item for item in call("d", "/api/v1/lists")[1]["lists"]
                           if item.get("pubkey") == pk2 and item.get("seq") == 1
                           and item.get("net", {}).get("seeding")), None)
        check(bool(d2_seeding), "D: becomes a holder for the second list too")
        b_still_seeding = next((item for item in call("b", "/api/v1/lists")[1]["lists"]
                                if item.get("pubkey") == pk and item.get("seq") == 2
                                and item.get("net", {}).get("seeding")), None)
        b2_still_seeding = next((item for item in call("b", "/api/v1/lists")[1]["lists"]
                                 if item.get("pubkey") == pk2 and item.get("seq") == 1
                                 and item.get("net", {}).get("seeding")), None)
        check(bool(b_still_seeding) and bool(b2_still_seeding),
              "B: continues seeding both lists after D has received them")
        print("PASS MediaMesh publisher-offline propagation: B -> late D")
    finally:
        for p in procs:
            p.terminate()
            p.wait(timeout=20)
        if not os.environ.get("KEEP"):
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
