#!/usr/bin/env python3
"""The web interface of the core: the Silo plugin's pages (plugins/mediamesh) served at /ui/.

    tools/ui-test.py build-linux/src/app/p2playd [--browser]

Checks: a browser at / goes to /ui/, a client gets the node's card; the three files are the
plugin's own, byte for byte, with the plugin's policy (CSP, nosniff); the API behind them asks
a login. With --browser (Playwright and Chromium needed): log in on the page, search a list in
Cyrillic, add a result, and the torrent is in the owner's library.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8191"
HTTP_PREFIX = ""


def request_url(path, prefixed=True):
    return BASE + (HTTP_PREFIX if prefixed else "") + path
OWNER_PASSWORD = "test"
OWNER_TOKEN = "ts_test00000000000000000000"


def check(cond, what):
    print(("OK   " if cond else "FAIL ") + what)
    if not cond:
        raise RuntimeError(what)


def start_daemon(daemon, data, base_path=""):
    # The UI suite covers local API behavior; it must not announce test state.
    settings_path = os.path.join(data, "settings.json")
    if not os.path.exists(settings_path):
        with open(settings_path, "w") as f:
            json.dump({
                "DisableDHT": True, "DisableMeshDirectory": True,
                "DisableUPNP": True, "EnableLPD": False,
            }, f)
    if not os.path.exists(os.path.join(data, "auth.json")):
        with open(os.path.join(data, "auth.json"), "w") as f:
            json.dump({"users": [{"username": "owner", "password": OWNER_PASSWORD,
                                  "api_token": OWNER_TOKEN}]}, f)
    log = open(os.path.join(data, "stdout.log"), "a")
    args = [daemon, "--data", data, "--port", "8191"]
    if base_path:
        args.extend(["--base-path", base_path])
    proc = subprocess.Popen(args,
                            stdout=log, stderr=subprocess.STDOUT)
    log.close()
    for _ in range(100):
        try:
            if get("/api/v1/system/ping")[0] == 200:
                return proc
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(0.1)
    raise RuntimeError("p2playd did not start")


def stop_daemon(proc):
    proc.terminate()
    proc.wait(timeout=20)


PLUGIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "plugins", "mediamesh")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def get(path, headers=None, prefixed=True):
    req = urllib.request.Request(request_url(path, prefixed), headers=headers or {})
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=10) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def call(path, body=None):
    req = urllib.request.Request(request_url(path), data=None if body is None else json.dumps(body).encode(),
                                 method="POST" if body is not None else "GET")
    req.add_header("Authorization", "Bearer " + OWNER_TOKEN)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"null")



def api_v1(method, path, body=None, token=OWNER_TOKEN, content_type=None, timeout=30):
    if isinstance(body, dict):
        payload = json.dumps(body, ensure_ascii=False).encode()
        content_type = content_type or "application/json"
    else:
        payload = body
    req = urllib.request.Request(request_url(path), data=payload, method=method)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        raw = error.read()
        return error.code, json.loads(raw) if raw else None


def multipart(fields, file_name, file_data):
    boundary = "p2play-ui-test-boundary"
    chunks = []
    for name, value in fields.items():
        chunks.extend([
            ("--" + boundary + "\r\n").encode(),
            ('Content-Disposition: form-data; name="' + name + '"\r\n\r\n').encode(),
            value.encode(), b"\r\n"
        ])
    chunks.extend([
        ("--" + boundary + "\r\n").encode(),
        ('Content-Disposition: form-data; name="file"; filename="' + file_name + '"\r\n').encode(),
        b"Content-Type: application/x-bittorrent\r\n\r\n",
        file_data, b"\r\n",
        ("--" + boundary + "--\r\n").encode()
    ])
    return b"".join(chunks), "multipart/form-data; boundary=" + boundary


def make_torrs_link(infohash, title, poster="", marks="", size=0, trackers=()):
    """Build the public torrs:// card representation (base62 of zlib metadata)."""
    import struct
    import zlib

    payload = bytearray(bytes.fromhex(infohash))

    def field(tag, value):
        raw = value.encode("utf-8")
        payload.append(tag)
        payload.extend(struct.pack("<H", len(raw)))
        payload.extend(raw)

    field(0, title)
    if poster:
        field(1, poster)
    if marks:
        field(3, marks)
    if size:
        payload.append(4)
        payload.extend(struct.pack("<Q", size))
    for tracker in trackers:
        field(2, tracker)

    compressed = zlib.compress(bytes(payload))
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    number = int.from_bytes(compressed, "big")
    digits = ""
    while number:
        number, remainder = divmod(number, 62)
        digits = alphabet[remainder] + digits
    leading_zeroes = 0
    for byte in compressed:
        if byte:
            break
        leading_zeroes += 1
    return "torrs://" + ("0" * leading_zeroes) + digits


def native_library():
    check(api_v1("GET", "/api/v1/library/torrents", token="")[0] == 401,
          "native library API requires a session token")
    check(api_v1("GET", "/api/v1/library/torrents")[0] == 200,
          "native library API accepts the Silo-compatible Bearer token")

    magnet_hash = "a" * 40
    magnet = "magnet:?xt=urn:btih:" + magnet_hash + "&dn=The%20Torrent"
    status, added = api_v1("POST", "/api/v1/torrents", {
        "link": magnet, "title": "Ёжик", "marks": "Animation"
    })
    check(status == 201 and added["torrent"]["hash"] == magnet_hash and added["torrent"]["marks"] == ["Animation"],
          "native API adds a magnet and stores a separate manual mark")
    status, active_library = api_v1("GET", "/api/v1/library/torrents?q=%D1%91%D0%B6%D0%B8%D0%BA")
    active_items = [item for item in active_library.get("items", [])
                    if item.get("hash") == magnet_hash]
    check(status == 200 and len(active_items) == 1
          and isinstance(active_items[0].get("state"), int)
          and 1 <= active_items[0]["state"] <= 3,
          "the library card exposes an active torrent state for the Web-UI marker")
    status, provider_edit = api_v1("PUT", "/api/v1/torrents/" + magnet_hash, {
        "original_title": "Original title",
        "tags": ["category:Animation", "id:imdb:tt12", "id:kinopoisk:301"]
    })
    edited_torrent = provider_edit.get("torrent", {})
    check(status == 200 and edited_torrent.get("original_title") == "Original title" and
          set(edited_torrent.get("tags", [])) ==
          {"category:Animation", "id:imdb:tt12", "id:kinopoisk:301"},
          "library users can update original title and IMDb/Kinopoisk IDs on existing torrents")
    status, invalid_provider_ids = api_v1("PUT", "/api/v1/torrents/" + magnet_hash, {
        "tags": ["id:imdb:tt", "id:kinopoisk:30x1"]
    })
    check(status == 400, "existing-torrent provider ID edits reject malformed IMDb and Kinopoisk values")

    for scheme in ("http", "https"):
        status, rejected = api_v1("POST", "/api/v1/torrents", {
            "link": scheme + "://127.0.0.1:9/private.torrent"
        })
        check(status == 400 and "publicly reachable" in rejected.get("error", ""),
              scheme.upper() + " torrent URLs reject loopback targets")

    second_hash = "b" * 40
    preview_hash = "d" * 40
    preview_tags = ["category:Series", "id:tmdb:movie-42"]
    status, preview = api_v1("POST", "/api/v1/torrents/preview", {
        "link": "magnet:?xt=urn:btih:" + preview_hash, "title": "Preview only", "tags": preview_tags
    })
    check(status == 200 and preview["preview"] and preview["torrent"]["hash"] == preview_hash and
          preview["torrent"].get("tags") == preview_tags and preview["torrent"].get("marks", []) == [],
          "native preview route returns a transient torrent and keeps typed IDs in memory")
    status, preview_library = api_v1("GET", "/api/v1/library/torrents?q=Preview%20only")
    check(status == 200 and all(item["hash"] != preview_hash for item in preview_library["items"]),
          "preview torrents and their typed IDs do not enter the persistent library")

    status, before_shared_preview = api_v1("GET", "/api/v1/torrents/" + magnet_hash)
    transient = {
        "link": make_torrs_link(magnet_hash, "Preview torrs title",
                                "https://example.invalid/preview.png", "Preview mark", 987654,
                                ["udp://127.0.0.1:1234/announce"]),
        "title": "Preview must not overwrite this", "marks": "Preview",
        "poster": "https://example.invalid/preview.jpg", "tags": ["category:Preview", "id:tmdb:movie-99"]
    }
    preview_status, _ = api_v1("POST", "/api/v1/torrents/preview", transient)
    status, after_shared_preview = api_v1("GET", "/api/v1/torrents/" + magnet_hash)
    before_torrent = before_shared_preview.get("torrent", {})
    after_torrent = after_shared_preview.get("torrent", {})
    check(status == 200 and preview_status == 200 and
          all(after_torrent.get(key) == before_torrent.get(key)
              for key in ("title", "marks", "category", "poster", "tags")),
          "a transient preview of an existing infohash cannot mutate its saved library metadata")

    status, added_second = api_v1("POST", "/api/v1/torrents", {
        "link": "magnet:?xt=urn:btih:" + second_hash,
        "title": "Alpha", "marks": "Drama, Mystery"
    })
    check(status == 201 and added_second["torrent"]["marks"] == ["Drama", "Mystery"],
          "native API accepts a second magnet and its user mark")
    fallback_hash = "c" * 40
    status, default_mark = api_v1("POST", "/api/v1/torrents", {
        "link": "magnet:?xt=urn:btih:" + fallback_hash, "title": "Auto-mark",
        "tags": ["category:Documentary"]
    })
    check(status == 201 and default_mark["torrent"]["marks"] == ["Documentary"],
          "the first ordinary catalog tag fills an unset user mark")
    # Keep this fixture separate from preview_hash above: preview tags are merged per infohash.
    explicit_hash = "9" * 40
    status, explicit_mark = api_v1("POST", "/api/v1/torrents", {
        "link": "magnet:?xt=urn:btih:" + explicit_hash, "title": "Explicit mark",
        "marks": "Personal", "tags": ["category:Documentary"]
    })
    check(status == 201 and explicit_mark["torrent"]["marks"] == ["Personal"] and
          explicit_mark["torrent"]["tags"] == ["category:Documentary"],
          "an explicit user mark stays independent from catalog tags")
    api_v1("DELETE", "/api/v1/torrents/" + fallback_hash)
    api_v1("DELETE", "/api/v1/torrents/" + explicit_hash)


    piece = hashlib.sha1(b"x").digest()
    info = (b"d6:lengthi1e4:name7:one.bin" +
            b"12:piece lengthi16384e6:pieces20:" + piece + b"e")
    torrent_file = b"d4:info" + info + b"e"
    # A non-empty poster marker disables automatic cover extraction for this tiny fixture.
    body, content_type = multipart({"title": "Uploaded", "marks": "Files",
                                    "poster": "fixture-poster"}, "uploaded.torrent", torrent_file)
    status, uploaded = api_v1("POST", "/api/v1/torrents", body, content_type=content_type)
    file_hash = uploaded["torrent"]["hash"] if uploaded and uploaded.get("torrent") else ""
    check(status == 201 and len(file_hash) == 40 and uploaded["torrent"]["marks"] == ["Files"],
          "native API accepts a binary multipart .torrent upload")

    status, searched = api_v1("GET", "/api/v1/library/torrents?q=%D0%B5%D0%B6%D0%B8%D0%BA")
    check(status == 200 and [x["hash"] for x in searched["items"]] == [magnet_hash],
          "library search folds Russian case and ё/е")
    status, mark_filtered = api_v1("GET", "/api/v1/library/torrents?mark=drama")
    check(status == 200 and len(mark_filtered["items"]) == 1 and mark_filtered["items"][0]["hash"] == second_hash,
          "library mark filtering is case-insensitive")
    status, second_mark_filter = api_v1("GET", "/api/v1/library/torrents?mark=mystery")
    check(status == 200 and len(second_mark_filter["items"]) == 1
          and second_mark_filter["items"][0]["hash"] == second_hash,
          "a comma-separated input is split into independently searchable marks")
    status, uncategorized = api_v1("GET", "/api/v1/library/torrents?mark=none")
    check(status == 200 and len(uncategorized["items"]) == 0,
          "library supports the unmarked filter")
    status, ordered = api_v1("GET", "/api/v1/library/torrents?sort=title&order=asc")
    titles = [item["title"] for item in ordered["items"]]
    check(status == 200 and titles == sorted(titles, key=str.casefold),
          "library title sort orders the complete result set")
    status, page = api_v1("GET", "/api/v1/library/torrents?sort=size&order=desc&offset=1&limit=1")
    check(status == 200 and len(page["items"]) == 1 and page["total"] == 3,
          "library pagination is applied after sorting and reports the full total")

    status, changed = api_v1("PUT", "/api/v1/torrents/" + second_hash,
                             {"title": "Updated Alpha", "marks": ["Series", "Documentary"]})
    check(status == 200 and changed["torrent"]["title"] == "Updated Alpha" and
          changed["torrent"]["marks"] == ["Series", "Documentary"],
          "library title and user mark can be updated via the native REST route")
    for mark_name in ("Series", "Documentary"):
        status, updated_mark_filter = api_v1(
            "GET", "/api/v1/library/torrents?mark=" + mark_name.lower())
        check(status == 200 and [item["hash"] for item in updated_mark_filter["items"]] == [second_hash],
              "updated marks remain independently filterable: " + mark_name)
    status, detail = api_v1("GET", "/api/v1/torrents/" + file_hash)
    check(status == 200 and "file_stats" in detail["details"],
          "native detailed torrent route exposes file metadata and per-user playback state")
    # Read-only library/file metadata endpoints must not reactivate an idle torrent.
    status, settings_before_idle = api_v1("GET", "/api/v1/settings")
    original_disconnect_timeout = settings_before_idle["settings"]["TorrentDisconnectTimeout"]
    status, shortened_idle = api_v1("PUT", "/api/v1/settings",
                                    {"settings": {"TorrentDisconnectTimeout": 5}})
    check(status == 200 and shortened_idle["settings"]["TorrentDisconnectTimeout"] == 5,
          "idle lifecycle regression temporarily shortens the disconnect timeout")
    # Do not poll an owner-only torrent route while waiting: every authorized
    # access refreshes lastUse and would itself postpone the idle close.
    time.sleep(8.0)
    status, cache_state = api_v1("GET", "/api/v1/torrents/" + file_hash + "/cache")
    inactive = status == 200 and not cache_state["active"]
    check(inactive, "uploaded test torrent reaches idle state before read-only metadata requests")
    status, idle_files = api_v1("GET", "/api/v1/torrents/" + file_hash + "/files")
    status2, idle_cache = api_v1("GET", "/api/v1/torrents/" + file_hash + "/cache")
    check(status == 200 and len(idle_files.get("files", [])) == 1 and
          status2 == 200 and not idle_cache["active"],
          "reading a cached file list does not reactivate an idle torrent")
    status, idle_share = api_v1("POST", "/api/v1/torrents/" + file_hash + "/files/0/share", {})
    status2, idle_cache = api_v1("GET", "/api/v1/torrents/" + file_hash + "/cache")
    check(status == 200 and idle_share.get("file") == "one.bin" and
          status2 == 200 and not idle_cache["active"],
          "creating a share URL from cached file metadata does not reactivate an idle torrent")
    status, idle_cover = api_v1("GET", "/api/v1/torrents/" + file_hash + "/files/0/cover")
    status2, idle_cache = api_v1("GET", "/api/v1/torrents/" + file_hash + "/cache")
    check(status == 404 and status2 == 200 and not idle_cache["active"],
          "a missing cached file cover does not wake a torrent just to return 404")
    status, wake = api_v1("POST", "/api/v1/torrents/" + file_hash + "/wake", {})
    check(status == 200 and wake.get("status") == "active",
          "the explicit wake route still activates a torrent when requested")
    status, restored_idle = api_v1("PUT", "/api/v1/settings",
                                   {"settings": {"TorrentDisconnectTimeout": original_disconnect_timeout}})
    check(status == 200, "idle lifecycle regression restores the original disconnect timeout")
    status, file_list = api_v1("GET", "/api/v1/torrents/" + file_hash + "/files");
    status, file_share = api_v1("POST", "/api/v1/torrents/" + file_hash + "/files/0/share", {})
    check(status == 200 and "/files/0/stream?token=" in file_share["url"] and file_share["file"],
          "file share URL contains the stable user token")
    status, torrent_share = api_v1("POST", "/api/v1/torrents/" + file_hash + "/share", {})
    check(status == 200 and "/stream?token=" in torrent_share["url"] and torrent_share["file"],
          "torrent share URL selects a playable file")
    check(status == 200, "native file-list route responds successfully")
    check(len(file_list.get("files", [])) == 1, "native file-list route returns one file")
    check(file_list["files"][0].get("name") == "one.bin",
          "native file-list route returns the correct torrent-relative filename")
    file_index = file_list["files"][0]["index"]
    check("id" not in file_list["files"][0], "native file-list response exposes only index")
    status, marked = api_v1("PUT", "/api/v1/torrents/" + file_hash + "/files/" + str(file_index) + "/viewed",
                            {"viewed": True})
    check(status == 200 and marked["viewed"],
          "native API can mark an individual file as watched")
    status, progress = api_v1("PUT", "/api/v1/torrents/" + file_hash + "/files/" + str(file_index) + "/progress",
                              {"position": 5.0, "duration": 120.0})
    check(status == 200 and progress["position"] == 5.0,
          "native API stores per-user file playback progress")
    status, history = api_v1("GET", "/api/v1/history")
    check(status == 200 and any(x["hash"] == file_hash and x["file_index"] == file_index
                                for x in history["history"]),
          "native history endpoint returns the current user's viewing activity")
    check(api_v1("GET", "/api/v1/progress")[0] == 404,
          "the old Continue Watching collection route is removed")
    status, file_listing = api_v1("GET", "/api/v1/torrents/" + file_hash + "/files")
    file_progress = file_listing.get("file_progress", [])
    check(status == 200 and any(row.get("index") == file_index and row.get("position") == 5.0
                                for row in file_progress),
          "per-file playback progress remains readable in torrent file details")
    status, cache = api_v1("GET", "/api/v1/torrents/" + file_hash + "/cache")
    check(status == 200 and cache["hash"] == file_hash and "global_cache" in cache,
          "native cache diagnostics expose per-torrent and global cache information")
    status, peers = api_v1("GET", "/api/v1/torrents/" + file_hash + "/peers")
    check(status == 200 and isinstance(peers["peers"], list),
          "native peer diagnostics return a list")
    status, reset = api_v1("DELETE", "/api/v1/torrents/" + file_hash + "/files/" + str(file_index) + "/progress")
    check(status == 200 and reset["status"] == "reset",
          "native API resets per-file viewed state and playback position")
    status, reset_history = api_v1("GET", "/api/v1/history")
    check(status == 200 and not any(x["hash"] == file_hash for x in reset_history["history"]),
          "reset progress removes the item from Continue Watching history")
    # Seed one history entry for the browser test below, after verifying reset behavior.
    status, browser_progress = api_v1("PUT", "/api/v1/torrents/" + file_hash + "/files/" + str(file_index) + "/progress",
                                      {"position": 25.0, "duration": 120.0})
    check(status == 200 and browser_progress["position"] == 25.0,
          "browser fixture stores a resumable playback position")
    status, bad_stream = api_v1("GET", "/api/v1/torrents/" + file_hash + "/files/999/stream")
    check(status == 404, "native stream route validates file indexes and library ownership")

    status, before_settings = api_v1("GET", "/api/v1/settings")
    check(status == 200 and
          before_settings["settings"].get("DisableDHT") is True and
          before_settings["settings"].get("DisableMeshDirectory") is True and
          before_settings["settings"].get("DisableUPNP") is True and
          before_settings["settings"].get("EnableLPD") is False,
          "UI test daemon stays outside public DHT, MediaMesh and LAN discovery")
    original_readahead = before_settings["settings"]["ReaderReadAHead"]
    original_disk_cache = before_settings["settings"]["DiskCacheEnabled"]
    original_disk_limit = before_settings["settings"]["DiskCacheSize"]
    check(status == 200 and "CacheListsInMemory" not in before_settings["settings"],
          "native settings no longer expose the retired full-RAM catalog index")
    status, legacy_cache_setting = api_v1("PUT", "/api/v1/settings",
                                          {"settings": {"CacheListsInMemory": True}})
    check(status == 400,
          "native settings reject attempts to re-enable the retired full-RAM catalog index")
    status, storage_settings = api_v1("PUT", "/api/v1/settings", {"settings": {
        "DiskCacheEnabled": True, "DiskCacheSize": 3 * 1024 * 1024 * 1024
    }})
    check(status == 200 and not storage_settings["restart_required"] and
          storage_settings["settings"]["DiskCacheEnabled"] and
          storage_settings["settings"]["DiskCacheSize"] == 3 * 1024 * 1024 * 1024,
          "streaming disk cache settings apply without changing catalog memory policy")
    status, disk_catalog = api_v1("GET", "/api/v1/catalog/search?q=UI")
    check(status == 200, "catalog search works with the disk-backed record index")
    status, restored_storage = api_v1("PUT", "/api/v1/settings", {"settings": {
        "DiskCacheEnabled": original_disk_cache, "DiskCacheSize": original_disk_limit
    }})
    check(status == 200 and
          restored_storage["settings"]["DiskCacheEnabled"] == original_disk_cache and
          restored_storage["settings"]["DiskCacheSize"] == original_disk_limit,
          "storage settings test restores the original streaming disk-cache settings")
    original_ipv6 = before_settings["settings"]["EnableIPv6"]
    status, staged_ipv6 = api_v1("PUT", "/api/v1/settings",
                                 {"settings": {"EnableIPv6": not original_ipv6}})
    check(status == 200 and staged_ipv6["restart_required"] and
          staged_ipv6["settings"]["EnableIPv6"] == (not original_ipv6),
          "changing the IPv6 peer listener requires a restart")
    status, restored_ipv6 = api_v1("PUT", "/api/v1/settings",
                                   {"settings": {"EnableIPv6": original_ipv6}})
    check(status == 200 and restored_ipv6["restart_required"] and
          restored_ipv6["settings"]["EnableIPv6"] == original_ipv6,
          "the original IPv6 listener setting is restored")
    original_lsd_ipv6 = before_settings["settings"]["LPDIPv6"]
    status, lsd_ipv6 = api_v1("PUT", "/api/v1/settings",
                              {"settings": {"LPDIPv6": not original_lsd_ipv6}})
    check(status == 200 and not lsd_ipv6["restart_required"] and
          lsd_ipv6["settings"]["LPDIPv6"] == (not original_lsd_ipv6),
          "IPv6 local peer discovery can be toggled independently at runtime")
    status, restored_lsd_ipv6 = api_v1("PUT", "/api/v1/settings",
                                       {"settings": {"LPDIPv6": original_lsd_ipv6}})
    check(status == 200 and not restored_lsd_ipv6["restart_required"] and
          restored_lsd_ipv6["settings"]["LPDIPv6"] == original_lsd_ipv6,
          "the original IPv6 local peer discovery setting is restored")
    original_mesh_directory = before_settings["settings"]["DisableMeshDirectory"]
    status, mesh_disabled = api_v1("PUT", "/api/v1/settings",
                                   {"settings": {"DisableMeshDirectory": not original_mesh_directory}})
    check(status == 200 and mesh_disabled["restart_required"],
          "changing public MediaMesh directory advertisement requires a restart")
    status, mesh_restored = api_v1("PUT", "/api/v1/settings",
                                   {"settings": {"DisableMeshDirectory": original_mesh_directory}})
    check(status == 200 and mesh_restored["restart_required"] and
          mesh_restored["settings"]["DisableMeshDirectory"] == original_mesh_directory,
          "the original public MediaMesh directory setting is restored")
    updated_readahead = 90 if original_readahead != 90 else 89
    status, saved_settings = api_v1("PUT", "/api/v1/settings",
                                   {"settings": {"ReaderReadAHead": updated_readahead}})
    check(status == 200 and saved_settings["settings"]["ReaderReadAHead"] == updated_readahead,
          "owner can update engine settings through the native API")
    status, _ = api_v1("PUT", "/api/v1/settings", {"settings": {"ReaderReadAHead": original_readahead}})
    check(status == 200, "engine settings test restores the original value")

    status, native_user = api_v1("POST", "/api/v1/users",
                                 {"username": "native-user", "password": "native-password", "rank": 10})
    check(status == 201 and native_user["username"] == "native-user",
          "native versioned user-management route creates a user")
    status, native_users = api_v1("GET", "/api/v1/users")
    check(status == 200 and any(x["id"] == native_user["id"] for x in native_users["users"]),
          "native user-management route lists accounts for an administrator")
    status, denied_log = api_v1("GET", "/api/v1/system/log", token=native_user["api_token"])
    check(status == 403, "ordinary users cannot read the P2Play log")
    status, denied_settings = api_v1("GET", "/api/v1/settings", token=native_user["api_token"])
    check(status == 403, "ordinary users cannot read owner-only engine settings")
    status, denied_cover_mode = api_v1("PUT", "/api/v1/settings",
                                       {"settings": {"CoverMode": "all"}},
                                       token=native_user["api_token"])
    check(status == 403, "ordinary users cannot change the cover extraction policy")
    status, denied_settings = api_v1("GET", "/api/v1/settings", token=native_user["api_token"])
    check(status == 403, "ordinary users cannot read owner-only engine settings")
    status, denied_cover_mode = api_v1("PUT", "/api/v1/settings",
                                       {"settings": {"CoverMode": "all"}},
                                       token=native_user["api_token"])
    check(status == 403, "ordinary users cannot change the cover extraction policy")

    status, log_tail = api_v1("GET", "/api/v1/system/log")
    check(status == 200 and log_tail.get("path", "").endswith("/p2play.log") and
          isinstance(log_tail.get("content"), str) and
          log_tail.get("bytes") == len(log_tail.get("content", "").encode("utf-8")) and
          log_tail.get("bytes", 0) <= 128 * 1024,
          "owner can read a bounded tail of the active P2Play log file")
    status, prefs = api_v1("GET", "/api/v1/preferences")
    check(status == 200 and prefs["preferences"] == {"language": "en", "theme": "light"},
          "native UI preferences default to English and light theme")
    status, prefs = api_v1("PUT", "/api/v1/preferences", {"language": "ru", "theme": "dark"})
    check(status == 200 and prefs["preferences"] == {"language": "ru", "theme": "dark"},
          "native UI preferences accept Russian and dark theme")
    status, auto_prefs = api_v1("PUT", "/api/v1/preferences", {"theme": "auto"})
    check(status == 200 and auto_prefs["preferences"]["theme"] == "auto",
          "native UI preferences persist automatic theme")
    status, dark_prefs = api_v1("PUT", "/api/v1/preferences", {"theme": "dark"})
    check(status == 200 and dark_prefs["preferences"]["theme"] == "dark",
          "native UI preferences can restore a fixed theme")
    status, other_prefs = api_v1("GET", "/api/v1/preferences", token=native_user["api_token"])
    check(status == 200 and other_prefs["preferences"] == {"language": "en", "theme": "light"},
          "UI preferences are isolated per user")
    status, invalid_prefs = api_v1("PUT", "/api/v1/preferences", {"language": "xx"})
    check(status == 400, "native UI preferences reject unsupported locales")
    status, restored_prefs = api_v1("PUT", "/api/v1/preferences", {"language": "en", "theme": "light"})
    check(status == 200 and restored_prefs["preferences"] == {"language": "en", "theme": "light"},
          "native UI preferences can be restored to defaults")

    status, marks = api_v1("GET", "/api/v1/library/marks")
    check(status == 200 and set(marks["marks"]) == {"Animation", "Files", "Series", "Documentary"},
          "library marks endpoint returns the current user's distinct marks")
    status_legacy, legacy_marks = api_v1("GET", "/api/v1/library/categories")
    check(status_legacy == 200 and set(legacy_marks["categories"]) == set(marks["marks"]),
          "the former categories route remains an alias for library marks")

    owner_user = call("/api/v1/users", {"username": "library-user", "password": "test-user", "rank": 10})
    user_token = owner_user["api_token"]
    status, own_before = api_v1("GET", "/api/v1/library/torrents", token=user_token)
    check(status == 200 and own_before["total"] == 0,
          "a second user starts with an isolated empty library")
    status, empty_page = api_v1(
        "GET", "/api/v1/library/torrents?offset=0&limit=1", token=user_token)
    status2, empty_marks = api_v1(
        "GET", "/api/v1/library/marks", token=user_token)
    check(status == 200 and empty_page["total"] == 0 and not empty_page["items"] and
          empty_page["offset"] == 0 and empty_page["limit"] == 1 and
          status2 == 200 and not empty_marks["marks"],
          "an empty library returns an empty first page and no marks")
    status, shared = api_v1("POST", "/api/v1/torrents", {
        "link": magnet, "title": "Ignored duplicate title", "marks": "Ignored"
    }, token=user_token)
    check(status == 201 and shared["torrent"]["hash"] == magnet_hash,
          "the same infohash can be saved by a second user")
    status, one_item = api_v1(
        "GET", "/api/v1/library/torrents?offset=0&limit=1", token=user_token)
    check(status == 200 and one_item["total"] == 1 and len(one_item["items"]) == 1 and
          one_item["items"][0]["hash"] == magnet_hash,
          "a library containing one membership returns exactly that item")
    status, same_hash_preview = api_v1("POST", "/api/v1/torrents/preview", {
        "link": magnet, "title": "Transient copy of an existing library torrent"
    })
    check(status == 200 and same_hash_preview.get("preview") and
          same_hash_preview["torrent"]["hash"] == magnet_hash,
          "the same user may hold an expiring preview grant for an existing library hash")
    status, _ = api_v1("DELETE", "/api/v1/torrents/" + magnet_hash)
    check(status == 200, "owner removes a torrent from only their library")
    status, owner_after = api_v1("GET", "/api/v1/library/torrents")
    status2, user_after = api_v1("GET", "/api/v1/library/torrents", token=user_token)
    check(status == 200 and magnet_hash not in [x["hash"] for x in owner_after["items"]] and
          status2 == 200 and magnet_hash in [x["hash"] for x in user_after["items"]],
          "removing one user's library entry preserves the other user's entry")
    status, _ = api_v1("DELETE", "/api/v1/torrents/" + magnet_hash, token=user_token)
    check(status == 200, "the second user can remove their own library entry")
    status, own_after = api_v1("GET", "/api/v1/library/torrents", token=user_token)
    check(status == 200 and own_after["total"] == 0,
          "the second user's library is empty after their own removal")

    # Exercise the native library's real server-side page contract above the 1000-row
    # page limit, isolated to a disposable account. A single portable import keeps this
    # deterministic and does not create active torrent sessions.
    page_hashes = [format(0x100000 + i, "040x") for i in range(1005)]
    page_cards = [
        make_torrs_link(
            infohash,
            "Native duplicate title" if i in (123, 456) else "Native page record %04d" % i,
            marks="Bulk", size=i + 1)
        for i, infohash in enumerate(page_hashes)
    ]
    uncategorized_hash = "f" * 40
    page_cards.append(make_torrs_link(
        uncategorized_hash, "Native uncategorized record"))
    page_payload = ("\n".join(page_cards) + "\n").encode()
    status, page_import = api_v1(
        "POST", "/api/v1/library/import", page_payload, token=user_token,
        content_type="text/plain; charset=utf-8", timeout=120)
    check(status == 200 and page_import["added"] == 1006 and
          page_import["rejected"] == 0 and page_import["skipped"] == 0,
          "native library imports a 1006-row pagination fixture into an isolated user "
          "(HTTP %s, response %s)" % (status, json.dumps(page_import, ensure_ascii=False)))

    status, first_page = api_v1(
        "GET", "/api/v1/library/torrents?sort=title&order=asc&offset=0&limit=1000",
        token=user_token)
    status2, second_page = api_v1(
        "GET", "/api/v1/library/torrents?sort=title&order=asc&offset=1000&limit=1000",
        token=user_token)
    paged_items = first_page.get("items", []) + second_page.get("items", [])
    paged_hashes = [item["hash"] for item in paged_items]
    paged_titles = [item["title"] for item in paged_items]
    check(status == 200 and status2 == 200 and first_page["total"] == 1006 and
          second_page["total"] == 1006 and first_page["offset"] == 0 and
          second_page["offset"] == 1000 and first_page["limit"] == 1000 and
          len(first_page["items"]) == 1000 and len(second_page["items"]) == 6 and
          len(set(paged_hashes)) == 1006 and set(paged_hashes) == set(page_hashes + [uncategorized_hash]),
          "library pagination returns every row once across the 1000-row boundary")
    check(paged_titles == sorted(paged_titles, key=str.casefold),
          "title sorting is applied to the full library before page slicing")
    duplicate_hashes = [item["hash"] for item in paged_items
                        if item["title"] == "Native duplicate title"]
    check(len(duplicate_hashes) == 2 and duplicate_hashes == sorted(duplicate_hashes),
          "equal titles use an infohash tie-breaker independent of import order")
    status, title_desc = api_v1(
        "GET", "/api/v1/library/torrents?sort=title&order=desc&offset=0&limit=1000",
        token=user_token)
    desc_titles = [item["title"] for item in title_desc.get("items", [])]
    check(status == 200 and title_desc["total"] == 1006 and
          desc_titles == sorted(desc_titles, key=str.casefold, reverse=True),
          "title sorting supports descending order after full-library sorting")

    status, filtered_tail = api_v1(
        "GET", "/api/v1/library/torrents?mark=bulk&sort=title&order=asc&offset=1000&limit=1000",
        token=user_token)
    check(status == 200 and filtered_tail["total"] == 1005 and
          len(filtered_tail["items"]) == 5 and
          all(item["marks"] == ["Bulk"] for item in filtered_tail["items"]),
          "mark filtering runs before pagination and keeps the final partial page")
    status, uncategorized_page = api_v1(
        "GET", "/api/v1/library/torrents?mark=none", token=user_token)
    check(status == 200 and uncategorized_page["total"] == 1 and
          [item["hash"] for item in uncategorized_page["items"]] == [uncategorized_hash],
          "the unmarked filter returns only records without a mark")
    status, page_marks = api_v1(
        "GET", "/api/v1/library/marks", token=user_token)
    check(status == 200 and set(page_marks["marks"]) == {"Bulk"},
          "library marks report the user's distinct non-empty marks")
    status, matching_page = api_v1(
        "GET", "/api/v1/library/torrents?q=Native%20page%20record%200999",
        token=user_token)
    status2, empty_page = api_v1(
        "GET", "/api/v1/library/torrents?q=no-such-native-record",
        token=user_token)
    check(status == 200 and matching_page["total"] == 1 and
          matching_page["items"][0]["hash"] == page_hashes[999] and
          status2 == 200 and empty_page["total"] == 0 and not empty_page["items"],
          "library query filtering supports one match and an empty result")
    status, largest = api_v1(
        "GET", "/api/v1/library/torrents?sort=size&order=desc&limit=1",
        token=user_token)
    status2, smallest = api_v1(
        "GET", "/api/v1/library/torrents?sort=size&order=asc&limit=1",
        token=user_token)
    check(status == 200 and largest["items"][0]["size"] == 1005 and
          status2 == 200 and smallest["items"][0]["size"] == 0,
          "size sorting supports both directions over the complete library")
    # Import one membership after the bulk fixture so its addedAt value is later.
    # This proves ordering, not merely that the two direction parameters are accepted.
    time.sleep(1.2)
    newest_date_hash = "e" * 40
    status, newest_import = api_v1(
        "POST", "/api/v1/library/import",
        (make_torrs_link(newest_date_hash, "Newest date-sort fixture") + "\n").encode(),
        token=user_token, content_type="text/plain; charset=utf-8")
    check(status == 200 and newest_import["added"] == 1 and
          newest_import["rejected"] == 0,
          "date-sort fixture is added after the original 1006-row page fixture")
    status, date_asc = api_v1(
        "GET", "/api/v1/library/torrents?sort=date&order=asc&limit=1",
        token=user_token)
    status2, date_desc = api_v1(
        "GET", "/api/v1/library/torrents?sort=date&order=desc&limit=1",
        token=user_token)
    check(status == 200 and status2 == 200 and date_asc["total"] == 1007 and
          date_desc["total"] == 1007 and
          date_desc["items"][0]["hash"] == newest_date_hash and
          date_asc["items"][0]["hash"] != newest_date_hash,
          "date sorting places the newest membership last in ascending and first in descending order")
    status, over_limit = api_v1(
        "GET", "/api/v1/library/torrents?limit=1001", token=user_token)
    status2, bad_sort = api_v1(
        "GET", "/api/v1/library/torrents?sort=invalid", token=user_token)
    status3, bad_order = api_v1(
        "GET", "/api/v1/library/torrents?order=sideways", token=user_token)
    check(status == 400 and status2 == 400 and status3 == 400,
          "library pagination and sorting reject out-of-contract parameters")
    status, isolated = api_v1(
        "GET", "/api/v1/library/torrents?q=Native%20page%20record")
    check(status == 200 and isolated["total"] == 0,
          "large library pages remain isolated to the account that imported them")

    # Native list inventory and scope APIs used by the search/manage dialogs.
    def publish_contract_list(name, infohash, title):
        status, created = api_v1("POST", "/api/v1/publish", {
            "name": name, "description": "Native dialog API regression fixture"
        })
        pubkey = created.get("pubkey", "") if created else ""
        check(status == 201 and len(pubkey) == 64,
              "native API creates a publisher list: " + name)
        record = {"ih": infohash, "title": title, "shard": "default",
                  "date": 1700000000, "size": 12345}
        status, pending = api_v1(
            "POST", "/api/v1/publish/" + pubkey + "/records",
            (json.dumps(record) + "\n").encode(),
            content_type="application/x-ndjson")
        check(status == 200 and pending["count"] == 1,
              "native API accepts a list record: " + name)
        status, released = api_v1(
            "POST", "/api/v1/publish/" + pubkey + "/release", {})
        check(status == 200 and released["seq"] >= 1,
              "native API releases a list version: " + name)
        return pubkey

    list_a = publish_contract_list(
        "Native dialog scope A", "1" * 40, "Native dialog scope Alpha")
    list_b = publish_contract_list(
        "Native dialog scope B", "2" * 40, "Native dialog scope Beta")
    scope_query = urllib.parse.urlencode({"q": "Native dialog scope"})
    status, all_scope = api_v1("GET", "/api/v1/catalog/search?" + scope_query)
    one_scope_query = urllib.parse.urlencode({
        "q": "Native dialog scope", "list": list_a
    })
    status2, one_scope = api_v1(
        "GET", "/api/v1/catalog/search?" + one_scope_query)
    many_scope_query = urllib.parse.urlencode({
        "q": "Native dialog scope", "lists": list_a + "," + list_b
    })
    status3, many_scope = api_v1(
        "GET", "/api/v1/catalog/search?" + many_scope_query)
    invalid_scope_query = urllib.parse.urlencode({
        "q": "Native dialog scope", "lists": "not-a-public-key"
    })
    status4, invalid_scope = api_v1(
        "GET", "/api/v1/catalog/search?" + invalid_scope_query)
    check(status == 200 and len(all_scope["results"]) == 2 and
          status2 == 200 and [x["hash"] for x in one_scope["results"]] == ["1" * 40] and
          status3 == 200 and {x["hash"] for x in many_scope["results"]} == {"1" * 40, "2" * 40} and
          status4 == 200 and not invalid_scope["results"],
          "catalog search supports all, one, multiple and invalid selected-list scopes without widening")

    status, list_inventory = api_v1("GET", "/api/v1/lists")
    inventory_keys = {item.get("pubkey") for item in list_inventory.get("lists", [])}
    status2, discovery = api_v1("GET", "/api/v1/lists/discover")
    status3, list_status = api_v1(
        "GET", "/api/v1/lists/" + list_a + "/status")
    check(status == 200 and {list_a, list_b}.issubset(inventory_keys) and
          status2 == 200 and isinstance(discovery.get("lists"), list) and
          status3 == 200 and list_status.get("pubkey") == list_a and
          list_status.get("seq", 0) >= 1 and "net" in list_status,
          "native list inventory, network discovery and per-list status expose the dialog contract")

    policy_path = "/api/v1/lists/" + list_a + "/policy"
    status, policy_before = api_v1("GET", policy_path)
    policy_update = {
        "shards": ["*"], "record_bytes": 128 * 1024 * 1024,
        "media_bytes": 64 * 1024 * 1024, "cache_bytes": 16 * 1024 * 1024
    }
    status2, policy_saved = api_v1("POST", policy_path, policy_update)
    status3, policy_after = api_v1("GET", policy_path)
    saved_policy = policy_after.get("policy", {})
    check(status == 200 and isinstance(policy_before.get("policy"), dict) and
          status2 == 200 and policy_saved.get("status") == "updated" and
          status3 == 200 and saved_policy.get("shards") == ["*"] and
          saved_policy.get("record_bytes") == policy_update["record_bytes"] and
          saved_policy.get("media_bytes") == policy_update["media_bytes"] and
          saved_policy.get("cache_bytes") == policy_update["cache_bytes"],
          "list policy supports reading and persisting shard and byte-budget selections")
    status, bad_shards = api_v1("POST", policy_path, {"shards": ["not a shard"]})
    status2, bad_budget = api_v1("POST", policy_path, {"record_bytes": -1})
    check(status == 400 and status2 == 400,
          "list policy rejects invalid shard names and negative budgets")

    status, denied_subscribe = api_v1(
        "POST", "/api/v1/lists/" + list_a, {}, token=user_token)
    status2, denied_unsubscribe = api_v1(
        "DELETE", "/api/v1/lists/" + list_a, token=user_token)
    status3, denied_policy = api_v1(
        "POST", policy_path, policy_update, token=user_token)
    check(status == 403 and status2 == 403 and status3 == 403,
          "ordinary users cannot subscribe, unsubscribe or change list policy")
    status, owner_unsubscribe = api_v1(
        "DELETE", "/api/v1/lists/" + list_a)
    check(status == 400 and "key would be lost" in owner_unsubscribe.get("error", ""),
          "a publisher cannot unsubscribe its own list and lose its signing key")

    status, removed_user = api_v1(
        "DELETE", "/api/v1/users/" + str(owner_user["id"]))
    check(status == 200 and removed_user.get("status") == "deleted",
          "pagination fixture account is removed after its native library regression checks")

    torrs_hash = "c" * 40
    remote_poster = "http://127.0.0.1:9/no-poster.png"
    torrs = make_torrs_link(torrs_hash, "Torrs Card Title", remote_poster, "Films", 123456,
                            ["udp://127.0.0.1:1234/announce"])
    status, torrs_added = api_v1("POST", "/api/v1/torrents", {"link": torrs})
    check(status == 201 and torrs_added["torrent"]["hash"] == torrs_hash and
          torrs_added["torrent"]["title"] == "Torrs Card Title",
          "native API parses a torrs:// card and imports its torrent metadata")
    check(torrs_added["torrent"]["poster"] == remote_poster,
          "an unsafe/unreachable torrs:// poster does not block the add or escape as a fetched image")
    status, _ = api_v1("DELETE", "/api/v1/torrents/" + torrs_hash)
    check(status == 200, "torrs:// regression torrent is removed from the test library")

    # A portable library file is catalogue data, not a request to activate every swarm.
    bulk_cards = [make_torrs_link(format(i, "040x"), "Bulk card %04d " % i + os.urandom(2048).hex(),
                                 marks="Bulk") for i in range(64)]
    bulk_text = ("\n".join(bulk_cards) + "\n").encode()
    check(len(bulk_text) > 100 * 1024, "bulk .torrs fixture is substantially larger than a small list")
    stats_status, stats_before = api_v1("GET", "/api/v1/system/stats")
    import_status, imported = api_v1("POST", "/api/v1/library/import", bulk_text,
                                     content_type="text/plain; charset=utf-8")
    stats_after_status, stats_after = api_v1("GET", "/api/v1/system/stats")
    check(import_status == 200 and imported["added"] == len(bulk_cards) and
          imported["rejected"] == 0 and imported["skipped"] == 0,
          "large .torrs import adds all catalogue cards")
    check(stats_status == 200 and stats_after_status == 200 and
          stats_after["stats"]["active_sessions"] == stats_before["stats"]["active_sessions"],
          "bulk .torrs import does not activate or download all imported swarms")
    for i in range(len(bulk_cards)):
        status, _ = api_v1("DELETE", "/api/v1/torrents/" + format(i, "040x"))
        check(status == 200, "bulk import test card can be removed")



def png_bytes(width, height):
    """A real PNG (RGB), no imaging library needed."""
    import struct
    import zlib

    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes([20 * row % 256, 60, 200]) * width for row in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) +
            chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def make_video(path, duration=3):
    """A short real video through ffmpeg; False when ffmpeg is not here."""
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc=size=320x240:rate=10:duration=" + str(duration), "-pix_fmt", "yuv420p", path],
                       check=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return False
    return os.path.exists(path) and os.path.getsize(path) > 0



def make_audio(path, duration=3):
    """Create an MP3 or AAC/M4A fixture through ffmpeg."""
    extension = os.path.splitext(path)[1].lower()
    codec = "aac" if extension in (".m4a", ".m4b", ".m4p") else "libmp3lame"
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "sine=frequency=440:sample_rate=44100:duration=" + str(duration),
                        "-c:a", codec, "-b:a", "96k", path], check=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return os.path.exists(path) and os.path.getsize(path) > 0


def make_audio_with_attached_cover(audio, picture):
    """Mux album artwork as an attached picture stream into MP3 or AAC/M4A."""
    base, extension = os.path.splitext(audio)
    poster_png, poster_jpg, output = base + ".cover.png", base + ".cover.jpg", base + ".with-cover" + extension
    with open(poster_png, "wb") as f:
        f.write(picture)
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", poster_png,
                        "-frames:v", "1", poster_jpg], check=True, timeout=30)
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", audio, "-i", poster_jpg,
                        "-map", "0:a:0", "-map", "1:v:0", "-c:a", "copy", "-c:v", "mjpeg",
                        "-disposition:v:0", "attached_pic", "-metadata:s:v:0", "title=Album cover",
                        output], check=True, timeout=60)
        os.replace(output, audio)
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        for path in (poster_png, poster_jpg, output):
            try:
                os.remove(path)
            except OSError:
                pass
    return os.path.exists(audio) and os.path.getsize(audio) > 0

def make_video_with_attached_cover(video, picture):
    """Put a real attached_pic video stream into MP4; False if ffmpeg cannot mux it."""
    base, extension = os.path.splitext(video)
    poster_png, poster_jpg, output = base + ".cover.png", base + ".cover.jpg", base + ".attached" + extension
    with open(poster_png, "wb") as f:
        f.write(picture)
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", poster_png,
                        "-frames:v", "1", poster_jpg], check=True, timeout=30)
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", video, "-i", poster_jpg,
                        "-map", "0:v:0", "-map", "1:v:0", "-c:v:0", "copy", "-c:v:1", "mjpeg",
                        "-disposition:v:1", "attached_pic", output], check=True, timeout=60)
        os.replace(output, video)
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        for path in (poster_png, poster_jpg, output):
            try:
                os.remove(path)
            except OSError:
                pass
    return os.path.exists(video) and os.path.getsize(video) > 0


def make_video_with_matroska_cover_attachment(video, picture):
    """Attach JPEG artwork to a Matroska video as codec_type=attachment."""
    base, _ = os.path.splitext(video)
    poster_png, poster_jpg, output = base + ".cover.png", base + ".cover.jpg", base + ".attached.mkv"
    with open(poster_png, "wb") as f:
        f.write(picture)
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", poster_png,
                        "-frames:v", "1", poster_jpg], check=True, timeout=30)
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", video, "-map", "0",
                        "-c", "copy", "-attach", poster_jpg, "-metadata:s:t:0", "mimetype=image/jpg",
                        "-metadata:s:t:0", "filename=cover.jpg", output], check=True, timeout=60)
        os.remove(video)
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        for path in (poster_png, poster_jpg):
            try:
                os.remove(path)
            except OSError:
                pass
    return os.path.exists(output) and os.path.getsize(output) > 0


def seed(directory, port):
    """Import libtorrent's python binding (as meshnet-test.py does) and seed a directory."""
    import libtorrent as lt

    files = lt.file_storage()

    def add(relative):
        full = os.path.join(directory, relative)
        for name in sorted(os.listdir(full)):
            child = relative + "/" + name
            if os.path.isdir(os.path.join(directory, child)):
                add(child)
            else:
                files.add_file(child, os.path.getsize(os.path.join(directory, child)))

    for name in sorted(os.listdir(directory)):
        if os.path.isdir(os.path.join(directory, name)):
            add(name)
    torrent = lt.create_torrent(files, 16384)
    lt.set_piece_hashes(torrent, directory)
    info = lt.torrent_info(lt.bencode(torrent.generate()))
    session = lt.session({"listen_interfaces": "127.0.0.1:%d" % port, "enable_dht": False,
                          "enable_lsd": False, "enable_upnp": False, "enable_natpmp": False})
    handle = session.add_torrent({"ti": info, "save_path": directory})
    handle.set_flags(lt.torrent_flags.seed_mode)
    deadline = time.time() + 60
    while not handle.is_seed() and time.time() < deadline:
        time.sleep(0.2)
    check(handle.is_seed(), "a local seeder holds the torrent for the cover test")
    return session, str(info.info_hash())


def cover_response(path, headers=None):
    request = urllib.request.Request(request_url(path), headers=headers or {})
    request.add_header("Authorization", "Bearer " + OWNER_TOKEN)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def wait_cover(cover_hash, seconds=180):
    deadline = time.time() + seconds
    while time.time() < deadline:
        status, headers, body = cover_response("/api/v1/torrents/" + cover_hash + "/cover")
        if status == 200:
            return headers, body
        if headers.get("X-P2Play-Cover") != "none":
            raise RuntimeError("the cover route answered " + str(status) + " without its marker")
        time.sleep(1)
    raise RuntimeError("no cover for " + cover_hash)


def wait_metadata(metadata_hash, seconds=180):
    deadline = time.time() + seconds
    while time.time() < deadline:
        status, value = api_v1("GET", "/api/v1/torrents/" + metadata_hash + "/metadata")
        if status == 200 and not value.get("updating", False):
            return value
        time.sleep(0.5)
    raise RuntimeError("torrent metadata refresh did not finish for " + metadata_hash)


def multipart_parts(fields, files):
    boundary = "p2play-poster-test-boundary"
    chunks = []
    for name, value in fields.items():
        chunks.extend([
            ("--" + boundary + "\r\n").encode(),
            ('Content-Disposition: form-data; name="' + name + '"\r\n\r\n').encode(),
            value.encode(), b"\r\n"
        ])
    for name, file_name, data, mime in files:
        chunks.extend([
            ("--" + boundary + "\r\n").encode(),
            ('Content-Disposition: form-data; name="' + name + '"; filename="' + file_name + '"\r\n').encode(),
            ("Content-Type: " + mime + "\r\n\r\n").encode(), data, b"\r\n"
        ])
    chunks.append(("--" + boundary + "--\r\n").encode())
    return b"".join(chunks), "multipart/form-data; boundary=" + boundary


def poster_bytes(path, token=OWNER_TOKEN):
    req = urllib.request.Request(request_url(path), headers={"Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def posters():
    """User-uploaded posters are stored on the node and served by its own authenticated URL."""
    torrent_hash = "c" * 40
    picture = png_bytes(12, 8)
    body, content_type = multipart_parts(
        {"link": "magnet:?xt=urn:btih:" + torrent_hash, "title": "Custom poster test"},
        [("poster_file", "custom.png", picture, "image/png")]
    )
    status, added = api_v1("POST", "/api/v1/torrents", body, content_type=content_type)
    poster_url = "/api/v1/torrents/" + torrent_hash + "/poster"
    check(status == 201 and added["torrent"]["poster"] == poster_url and
          added["torrent"]["cover"] is False,
          "multipart add stores the custom poster URL in the torrent JSON")
    status, headers, image = poster_bytes(poster_url)
    check(status == 200 and headers.get("Content-Type") == "image/png" and
          headers.get("X-P2Play-Poster") == "client" and image == picture,
          "the P2Play poster route returns the exact uploaded bytes")
    status, detail = api_v1("GET", "/api/v1/torrents/" + torrent_hash)
    check(status == 200 and detail["torrent"]["poster"] == poster_url and
          detail["torrent"]["cover"] is False,
          "a user poster takes priority over automatic cover extraction")
    status, denied = api_v1("POST", poster_url, {"url": "http://127.0.0.1/private.png"})
    check(status == 400, "poster URL fetching refuses loopback and private targets")
    status, removed = api_v1("DELETE", poster_url)
    check(status == 200 and removed["status"] == "removed",
          "a custom poster can be removed from the torrent")
    status, _, _ = poster_bytes(poster_url)
    check(status == 404, "the custom poster bytes are removed with the poster")
    status, _ = api_v1("DELETE", "/api/v1/torrents/" + torrent_hash)
    check(status == 200, "the custom-poster test torrent can be removed")


def covers(workdir):
    """A cover for a torrent added without a poster: file image, embedded artwork, optional frame."""
    status, settings = api_v1("GET", "/api/v1/settings")
    cover_settings = settings["settings"]
    original_cover_mode = cover_settings.get("CoverMode", "library")
    check(status == 200 and cover_settings.get("CoverFiles") is True and
          cover_settings.get("CoverEmbedded") is True and cover_settings.get("CoverProbe") is True and
          original_cover_mode == "library",
          "image files, embedded artwork and a final frame fallback default on; automatic content extraction remains library-only")
    try:
        import libtorrent  # noqa: F401
    except ImportError:
        print("SKIP the cover tests: the libtorrent binding is not installed")
        status, headers, _ = cover_response("/api/v1/torrents/" + "f" * 40 + "/cover")
        check(status == 404, "the cover route is not reachable for a torrent outside the library")
        return

    # the anonymous library entry of a torrent no seeder has: no cover, and that is remembered
    quiet = "f" * 40
    status, added = api_v1("POST", "/api/v1/torrents", {"link": "magnet:?xt=urn:btih:" + quiet})
    check(status == 201 and added["torrent"]["cover"] is False,
          "a torrent without a picture reports no cover in the library listing")
    status, headers, _ = cover_response("/api/v1/torrents/" + quiet + "/cover")
    check(status == 404 and headers.get("X-P2Play-Cover") == "none",
          "the cover route says there is no cover yet")

    # a poster the client sent is never replaced by the extractor
    explicit = "1" * 40
    status, named = api_v1("POST", "/api/v1/torrents", {"link": "magnet:?xt=urn:btih:" + explicit,
                                                       "poster": "http://example.invalid/p.jpg"})
    check(status == 201 and named["torrent"]["poster"] == "http://example.invalid/p.jpg" and
          named["torrent"]["cover"] is False,
          "a poster sent by the client keeps the torrent out of the cover extraction")

    root = os.path.join(workdir, "seed")
    os.makedirs(os.path.join(root, "Show"))
    picture = png_bytes(24, 16)
    with open(os.path.join(root, "Show", "poster.png"), "wb") as f:
        f.write(picture)
    video = os.path.join(root, "Show", "movie.mp4")
    has_ffmpeg = make_video(video)
    session, seeded = seed(root, 7811)
    try:
        status, added = api_v1("POST", "/api/v1/torrents", {
            "link": "magnet:?xt=urn:btih:" + seeded + "&dn=Show&x.pe=127.0.0.1:7811",
            "title": "Show"})
        check(status == 201 and added["torrent"]["hash"] == seeded,
              "the cover test torrent is in the library")
        headers, body = wait_cover(seeded)
        check(headers.get("Content-Type") == "image/png" and body == picture,
              "the cover is the poster image found inside the torrent")
        source = headers.get("X-P2Play-Cover", "")
        check(source.startswith("torrent:") and source.endswith("poster.png"),
              "the cover says which file of the torrent it came from: " + source)
        with open(os.path.join(workdir, "covers", seeded + ".img"), "rb") as f:
            check(f.read() == picture, "the cover is cached on disk by infohash")
        status, listed = api_v1("GET", "/api/v1/library/torrents?q=Show")
        entry = [x for x in listed["items"] if x["hash"] == seeded]
        check(status == 200 and entry and entry[0]["cover"] is True and
              entry[0]["cover_source"].endswith("poster.png"),
              "the library listing reports the cover and where it came from")
        etag = headers.get("ETag", "")
        check(etag != "", "the cover has an ETag")
        check(cover_response("/api/v1/torrents/" + seeded + "/cover",
                             {"If-None-Match": etag})[0] == 304,
              "a client that has the cover gets 304, not the bytes again")
        status, dropped = api_v1("DELETE", "/api/v1/torrents/" + seeded + "/cover")
        check(status == 200 and dropped["status"] == "dropped",
              "an owner can drop the cached cover")
        check(cover_response("/api/v1/torrents/" + seeded + "/cover")[0] == 404,
              "the dropped cover is gone")
        status, extracting = api_v1("POST", "/api/v1/torrents/" + seeded + "/cover", {})
        check(status == 202 and extracting["status"] == "extracting",
              "a refresh asks the server to extract the cover again")
        headers, body = wait_cover(seeded)
        check(body == picture, "the cover is extracted again after a refresh")
        status, cover_detail = api_v1("GET", "/api/v1/torrents/" + seeded)
        check(status == 200 and cover_detail.get("can_delete_poster") is True,
              "an automatically extracted cover is offered to administrators for deletion")
        status, removed_auto = api_v1("DELETE", "/api/v1/torrents/" + seeded + "/poster")
        check(status == 200 and removed_auto.get("status") == "removed",
              "the unified poster delete route also removes an automatic torrent cover")
        check(cover_response("/api/v1/torrents/" + seeded + "/cover")[0] == 404,
              "deleting an automatic poster removes its cached image without recreating it")
        status, after_delete = api_v1("GET", "/api/v1/torrents/" + seeded)
        check(status == 200 and after_delete.get("can_delete_poster") is False,
              "the poster manager hides delete when the torrent has no poster")

        status, refused = api_v1("POST", "/api/v1/torrents/" + explicit + "/cover", {})
        check(status == 409, "a torrent with a poster of its own is not given a server cover")

        # Do not stop after an arbitrary number of invalid image candidates.
        image_search_root = os.path.join(workdir, "image-search")
        os.makedirs(os.path.join(image_search_root, "ImageSearch"))
        for name in ("poster.png", "cover.png", "folder.png", "front.png"):
            with open(os.path.join(image_search_root, "ImageSearch", name), "wb") as f:
                f.write(b"not an image")
        with open(os.path.join(image_search_root, "ImageSearch", "extra-art.png"), "wb") as f:
            f.write(picture)
        image_search_session, image_search_hash = seed(image_search_root, 7815)
        try:
            status, added = api_v1("POST", "/api/v1/torrents", {
                "link": "magnet:?xt=urn:btih:" + image_search_hash +
                        "&dn=ImageSearch&x.pe=127.0.0.1:7815",
                "title": "Image candidate fallback"})
            check(status == 201, "the image-candidate fallback torrent is in the library")
            image_headers, image_body = wait_cover(image_search_hash)
            check(image_body == picture and image_headers.get("X-P2Play-Cover") == "torrent:extra-art.png",
                  "image search continues beyond four invalid named candidates")
        finally:
            image_search_session.pause() if hasattr(image_search_session, "pause") else None
            api_v1("DELETE", "/api/v1/torrents/" + image_search_hash)

        # A preview is volatile. The content policy changes live, but only "all"
        # may inspect its files. Provider-ID lookup itself is independent of the mode.
        preview_root = os.path.join(workdir, "preview-policy")
        os.makedirs(os.path.join(preview_root, "PreviewPolicy"))
        with open(os.path.join(preview_root, "PreviewPolicy", "poster.png"), "wb") as f:
            f.write(picture)
        preview_session, preview_policy_hash = seed(preview_root, 7814)
        preview_link = ("magnet:?xt=urn:btih:" + preview_policy_hash +
                        "&dn=PreviewPolicy&x.pe=127.0.0.1:7814")
        preview_tag = "id:tmdb:movie-42"
        preview_cache = os.path.join(workdir, "covers", preview_policy_hash + ".img")
        preview_metadata = os.path.join(workdir, "covers", preview_policy_hash + ".json")
        try:
            status, mode_off = api_v1("PUT", "/api/v1/settings", {"settings": {"CoverMode": "off"}})
            check(status == 200 and mode_off["settings"]["CoverMode"] == "off" and
                  not mode_off["restart_required"],
                  "CoverMode=off applies immediately without restart")
            status, preview_only = api_v1("POST", "/api/v1/torrents/preview", {
                "link": preview_link, "title": "Preview policy", "tags": ["category:Preview", preview_tag]
            })
            check(status == 200 and preview_only.get("preview") and
                  preview_only["torrent"].get("tags") == ["category:Preview", preview_tag],
                  "preview accepts provider IDs without creating a library entry")
            status, queued = api_v1("POST", "/api/v1/torrents/" + preview_policy_hash + "/metadata", {})
            check(status == 202, "known-ID metadata refresh can be requested for a transient preview")
            time.sleep(2)
            check(not os.path.exists(preview_cache) and
                  cover_response("/api/v1/torrents/" + preview_policy_hash + "/cover")[0] == 404,
                  "CoverMode=off blocks torrent-content extraction for a preview")

            status, mode_library = api_v1("PUT", "/api/v1/settings", {"settings": {"CoverMode": "library"}})
            check(status == 200 and mode_library["settings"]["CoverMode"] == "library" and
                  not mode_library["restart_required"],
                  "CoverMode=library applies immediately without restart")
            status, queued = api_v1("POST", "/api/v1/torrents/" + preview_policy_hash + "/metadata", {})
            check(status == 202, "preview metadata can be refreshed again after a live mode change")
            time.sleep(2)
            check(not os.path.exists(preview_cache) and
                  cover_response("/api/v1/torrents/" + preview_policy_hash + "/cover")[0] == 404,
                  "CoverMode=library does not extract content from a non-library preview")

            status, mode_all = api_v1("PUT", "/api/v1/settings", {"settings": {"CoverMode": "all"}})
            check(status == 200 and mode_all["settings"]["CoverMode"] == "all" and
                  not mode_all["restart_required"],
                  "CoverMode=all applies immediately without restart")
            status, queued = api_v1("POST", "/api/v1/torrents/" + preview_policy_hash + "/metadata", {})
            check(status == 202, "the transient preview can be re-queued under the permissive mode")
            preview_headers, preview_image = wait_cover(preview_policy_hash)
            check(preview_image == picture and preview_headers.get("X-P2Play-Cover", "").endswith("poster.png"),
                  "CoverMode=all extracts and caches an image from a transient preview")
            preview_resume = os.path.join(workdir, "torrents", preview_policy_hash + ".resume")
            check(not os.path.exists(preview_resume),
                  "transient cover extraction does not write persistent torrent resume data")
            status, preview_library = api_v1("GET", "/api/v1/library/torrents?q=Preview%20policy")
            check(status == 200 and all(x["hash"] != preview_policy_hash for x in preview_library["items"]),
                  "even a preview whose cover was extracted never enters the persistent library")
            with open(preview_metadata, encoding="utf-8") as f:
                saved_cover_metadata = json.load(f)
            check(isinstance(saved_cover_metadata.get("last_use"), int) and saved_cover_metadata["last_use"] > 0,
                  "cover cache records the last access timestamp")
            old_access = int(time.time()) - 3 * 24 * 60 * 60
            saved_cover_metadata["last_use"] = old_access
            with open(preview_metadata, "w", encoding="utf-8") as f:
                json.dump(saved_cover_metadata, f)
            status, _, _ = cover_response("/api/v1/torrents/" + preview_policy_hash + "/cover")
            with open(preview_metadata, encoding="utf-8") as f:
                touched_cover_metadata = json.load(f)
            check(status == 200 and touched_cover_metadata.get("last_use", 0) > old_access,
                  "reading a cached cover refreshes last_use on disk")
            status, removed_preview = api_v1("DELETE", "/api/v1/torrents/" + preview_policy_hash)
            check(status == 200, "a transient preview can be removed explicitly")
            status, missing_preview = api_v1("GET", "/api/v1/torrents/" + preview_policy_hash)
            check(status == 404 and os.path.exists(preview_cache),
                  "removing the transient torrent keeps its shared infohash cover cache")
        finally:
            api_v1("PUT", "/api/v1/settings", {"settings": {"CoverMode": original_cover_mode}})
            preview_session.pause() if hasattr(preview_session, "pause") else None
    finally:
        session.pause() if hasattr(session, "pause") else None

    # Embedded attached_pic takes priority over the frame fallback, which is enabled by default.
    import shutil
    if has_ffmpeg and shutil.which("ffprobe"):
        embedded_dir = os.path.join(workdir, "embedded")
        os.makedirs(os.path.join(embedded_dir, "EmbeddedArt"))
        embedded_video = os.path.join(embedded_dir, "EmbeddedArt", "movie.mp4")
        embedded_ok = make_video(embedded_video) and make_video_with_attached_cover(embedded_video, picture)
        check(embedded_ok, "a video with an attached cover stream can be muxed")
        if embedded_ok:
            embedded_session, embedded_hash = seed(embedded_dir, 7813)
            try:
                status, added = api_v1("POST", "/api/v1/torrents", {
                    "link": "magnet:?xt=urn:btih:" + embedded_hash + "&dn=EmbeddedArt&x.pe=127.0.0.1:7813",
                    "title": "Embedded artwork"})
                check(status == 201, "the embedded-art torrent is in the library")
                headers, body = wait_cover(embedded_hash)
                check(headers.get("Content-Type") == "image/jpeg" and
                      headers.get("X-P2Play-Cover", "").startswith("embedded:"),
                      "the server extracts attached_pic artwork before any frame fallback")
                status, file_listing = api_v1("GET", "/api/v1/torrents/" + embedded_hash + "/files?wait=15")
                movie_file = next((x for x in file_listing.get("files", [])
                                   if x.get("path", "").endswith("movie.mp4")), None)
                check(status == 200 and movie_file is not None and
                      "index" in movie_file and "id" not in movie_file,
                      "the embedded-art torrent exposes only its native file index")
                if movie_file is not None:
                    file_index = movie_file["index"]
                    status, file_media = api_v1("GET", "/api/v1/torrents/" + embedded_hash +
                                                "/files/" + str(file_index) + "/metadata")
                    media = file_media.get("media", {})
                    check(status == 200 and media.get("known") is True and media.get("duration", 0) > 0 and
                          any(track.get("width", 0) > 0 and track.get("height", 0) > 0
                              for track in media.get("videos", [])),
                          "a file metadata GET cache miss probes duration, streams and artwork on the P2Play server")
                    check(file_media.get("cover") is True and file_media.get("cover_url", "").endswith(
                          "/files/" + str(file_index) + "/cover") and
                          "token=" not in file_media.get("cover_url", "") and
                          file_media.get("can_set_poster") is True and
                          file_media.get("torrent_poster_kind") == "cover",
                          "file metadata returns its cached cover, torrent fallback and admin action capability")
                    status, file_cover_headers, file_cover = poster_bytes(
                        "/api/v1/torrents/" + embedded_hash + "/files/" + str(file_index) + "/cover")
                    check(status == 200 and file_cover_headers.get("X-P2Play-Cover", "").startswith("embedded:") and
                          file_cover_headers.get("Content-Type") == "image/jpeg" and len(file_cover) > 1000,
                          "the per-file cover endpoint returns the embedded picture")
                    file_cover_cache = os.path.join(workdir, "covers", embedded_hash + "-f" +
                                                     str(file_index) + ".img")
                    file_media_cache = os.path.join(workdir, "covers", embedded_hash + "-f" +
                                                     str(file_index) + ".json")
                    check(os.path.exists(file_cover_cache) and os.path.exists(file_media_cache),
                          "file-specific cover and metadata are cached by infohash and ordered file index")

                    # Simulate the unversioned cache written by the previous probe implementation.
                    with open(file_media_cache, encoding="utf-8") as f:
                        stale_file_media = json.load(f)
                    stale_file_media.pop("probe_version", None)
                    with open(file_media_cache, "w", encoding="utf-8") as f:
                        json.dump(stale_file_media, f)
                    status, file_media_again = api_v1("GET", "/api/v1/torrents/" + embedded_hash +
                                                      "/files/" + str(file_index) + "/metadata")
                    with open(file_media_cache, encoding="utf-8") as f:
                        current_file_media = json.load(f)
                    check(status == 200 and file_media_again.get("cover") is True and
                          current_file_media.get("probe_version") == 2 and
                          os.path.exists(file_cover_cache),
                          "an unversioned per-file cache is invalidated and embedded artwork is probed again")

                    status, file_user = api_v1("POST", "/api/v1/users", {
                        "username": "file-cover-user", "password": "file-cover-password", "rank": 10
                    })
                    check(status == 201, "a regular user can be created for file-poster permission testing")
                    file_user_token = file_user["api_token"]
                    status, user_added = api_v1("POST", "/api/v1/torrents", {
                        "link": "magnet:?xt=urn:btih:" + embedded_hash
                    }, token=file_user_token)
                    check(status == 201 and user_added["torrent"]["hash"] == embedded_hash,
                          "the regular user can add the same torrent to their own library")
                    status, user_file_media = api_v1("GET", "/api/v1/torrents/" + embedded_hash +
                                                     "/files/" + str(file_index) + "/metadata",
                                                     token=file_user_token)
                    check(status == 200 and user_file_media.get("cover") is True and
                          user_file_media.get("can_set_poster") is False,
                          "a regular user can read file metadata but is not offered poster promotion")
                    status, denied_poster = api_v1("POST", "/api/v1/torrents/" + embedded_hash +
                                                   "/files/" + str(file_index) + "/poster", {},
                                                   token=file_user_token)
                    check(status == 403,
                          "the server rejects file-to-torrent poster promotion for rank below 50")
                    status, _ = api_v1("DELETE", "/api/v1/torrents/" + embedded_hash, token=file_user_token)
                    check(status == 200, "the regular user's temporary library entry can be removed")

                    status, promoted = api_v1("POST", "/api/v1/torrents/" + embedded_hash +
                                              "/files/" + str(file_index) + "/poster", {})
                    check(status == 200 and promoted.get("file_index") == file_index,
                          "an administrator can promote a cached embedded file cover to the torrent poster")
                    status, selected_poster_headers, selected_poster = poster_bytes(
                        "/api/v1/torrents/" + embedded_hash + "/poster")
                    check(status == 200 and selected_poster == file_cover and
                          selected_poster_headers.get("X-P2Play-Poster") == "client",
                          "the torrent poster endpoint serves the exact selected file-cover bytes")
                    status, selected_torrent = api_v1("GET", "/api/v1/torrents/" + embedded_hash)
                    check(status == 200 and selected_torrent["torrent"].get("poster", "").endswith("/poster") and
                          selected_torrent["torrent"].get("cover") is False,
                          "the selected file cover becomes the torrent's explicit poster")
            finally:
                embedded_session.pause() if hasattr(embedded_session, "pause") else None
                api_v1("DELETE", "/api/v1/torrents/" + embedded_hash)
            if movie_file is not None:
                check(os.path.exists(file_cover_cache),
                      "removing the library torrent preserves its per-file cover cache")
    else:
        print("SKIP the embedded-attached-picture test: ffmpeg or ffprobe is not here")

    # Only the largest video is probed automatically; smaller episodes remain available for
    # explicit per-file probing and administrator poster selection.
    if has_ffmpeg and shutil.which("ffprobe"):
        multi_video_dir = os.path.join(workdir, "multi-video")
        multi_video_folder = os.path.join(multi_video_dir, "MultiVideo")
        os.makedirs(multi_video_folder)
        main_video = os.path.join(multi_video_folder, "main.mp4")
        side_video = os.path.join(multi_video_folder, "bonus.mp4")
        main_ok = make_video(main_video, duration=15)
        side_ok = make_video(side_video, duration=2) and make_video_with_attached_cover(side_video, picture)
        check(main_ok and side_ok and os.path.getsize(main_video) > os.path.getsize(side_video),
              "the multi-video torrent has a larger unadorned main video and a smaller covered video")
        if main_ok and side_ok and os.path.getsize(main_video) > os.path.getsize(side_video):
            multi_video_session, multi_video_hash = seed(multi_video_dir, 7816)
            try:
                status, added = api_v1("POST", "/api/v1/torrents", {
                    "link": "magnet:?xt=urn:btih:" + multi_video_hash +
                            "&dn=MultiVideo&x.pe=127.0.0.1:7816",
                    "title": "Largest video selection and manual secondary-artwork override"})
                check(status == 201, "the multi-video embedded-art torrent is in the library")
                headers, body = wait_cover(multi_video_hash)
                check(headers.get("X-P2Play-Cover") == "probe" and
                      headers.get("Content-Type") == "image/jpeg" and len(body) > 1000,
                      "the smaller episode is not probed automatically; the largest video's frame is the fallback")
                status, listing = api_v1("GET", "/api/v1/torrents/" + multi_video_hash + "/files?wait=15")
                smaller = next((entry for entry in listing.get("files", [])
                                if entry.get("path", "").endswith("bonus.mp4")), None)
                check(status == 200 and smaller is not None,
                      "a non-primary episode remains available for manual file selection")
                if smaller is not None:
                    file_index = smaller["index"]
                    media_status, media = api_v1(
                        "GET", "/api/v1/torrents/" + multi_video_hash + "/files/" +
                        str(file_index) + "/metadata")
                    check(media_status == 200 and media.get("cover") is True,
                          "an administrator can probe embedded artwork in a non-primary episode on demand")
                    promoted_status, promoted = api_v1(
                        "POST", "/api/v1/torrents/" + multi_video_hash + "/files/" +
                        str(file_index) + "/poster", {})
                    check(promoted_status == 200 and promoted.get("file_index") == file_index,
                          "an administrator can manually promote that episode's artwork to the torrent poster")
                    poster_status, poster_headers, poster_body = poster_bytes(
                        "/api/v1/torrents/" + multi_video_hash + "/poster")
                    check(poster_status == 200 and poster_headers.get("X-P2Play-Poster") == "client" and
                          len(poster_body) > 1000,
                          "the manually selected secondary artwork is served as the torrent poster")
            finally:
                multi_video_session.pause() if hasattr(multi_video_session, "pause") else None
                api_v1("DELETE", "/api/v1/torrents/" + multi_video_hash)

    # Audio-only torrents use embedded album artwork from MP3, AAC/M4A and similar files.
    if has_ffmpeg and shutil.which("ffprobe"):
        audio_dir = os.path.join(workdir, "audio-only")
        audio_folder = os.path.join(audio_dir, "AudioOnly")
        os.makedirs(audio_folder)
        plain_mp3 = os.path.join(audio_folder, "00-unadorned.mp3")
        covered_mp3 = os.path.join(audio_folder, "01-album.mp3")
        covered_aac = os.path.join(audio_folder, "02-album.m4a")
        plain_ok = make_audio(plain_mp3, duration=2)
        mp3_ok = make_audio(covered_mp3, duration=20) and make_audio_with_attached_cover(covered_mp3, picture)
        aac_ok = make_audio(covered_aac, duration=3) and make_audio_with_attached_cover(covered_aac, picture)
        check(plain_ok and mp3_ok and aac_ok,
              "an audio-only torrent can contain unadorned MP3, covered MP3 and covered AAC/M4A files")
        if plain_ok and mp3_ok and aac_ok:
            audio_session, audio_hash = seed(audio_dir, 7817)
            try:
                status, added = api_v1("POST", "/api/v1/torrents", {
                    "link": "magnet:?xt=urn:btih:" + audio_hash +
                            "&dn=AudioOnly&x.pe=127.0.0.1:7817",
                    "title": "Audio-only embedded artwork"})
                check(status == 201, "the audio-only embedded-art torrent is in the library")
                headers, body = wait_cover(audio_hash)
                check(headers.get("X-P2Play-Cover") == "embedded:01-album.mp3" and
                      headers.get("Content-Type") == "image/jpeg" and len(body) > 1000,
                      "the largest audio file is checked for artwork when the torrent has no video files")
                status, listing = api_v1("GET", "/api/v1/torrents/" + audio_hash + "/files?wait=15")
                audio_files = listing.get("files", []) if status == 200 else []
                for file_name, expected in (("00-unadorned.mp3", False),
                                            ("01-album.mp3", True), ("02-album.m4a", True)):
                    item = next((entry for entry in audio_files
                                 if entry.get("path", "").endswith(file_name)), None)
                    if item is None:
                        check(False, "the audio-only torrent exposes " + file_name)
                        continue
                    media_status, metadata = api_v1(
                        "GET", "/api/v1/torrents/" + audio_hash + "/files/" +
                        str(item["index"]) + "/metadata")
                    check(media_status == 200 and metadata.get("cover") is expected,
                          file_name + " metadata reports the expected embedded-art state")
            finally:
                audio_session.pause() if hasattr(audio_session, "pause") else None
                api_v1("DELETE", "/api/v1/torrents/" + audio_hash)

    # The largest audio file is still checked after the largest video in mixed torrents.
    if has_ffmpeg and shutil.which("ffprobe"):
        mixed_dir = os.path.join(workdir, "mixed-video-audio")
        mixed_folder = os.path.join(mixed_dir, "MixedMedia")
        os.makedirs(mixed_folder)
        mixed_video = os.path.join(mixed_folder, "feature.mp4")
        mixed_audio = os.path.join(mixed_folder, "album.mp3")
        mixed_video_ok = make_video(mixed_video, duration=12)
        mixed_audio_ok = make_audio(mixed_audio, duration=4) and make_audio_with_attached_cover(mixed_audio, picture)
        check(mixed_video_ok and mixed_audio_ok,
              "a mixed torrent can contain an ordinary video and an MP3 with embedded album artwork")
        if mixed_video_ok and mixed_audio_ok:
            mixed_session, mixed_hash = seed(mixed_dir, 7818)
            try:
                status, added = api_v1("POST", "/api/v1/torrents", {
                    "link": "magnet:?xt=urn:btih:" + mixed_hash +
                            "&dn=MixedMedia&x.pe=127.0.0.1:7818",
                    "title": "Mixed video and audio artwork"})
                check(status == 201, "the mixed-media torrent is in the library")
                headers, body = wait_cover(mixed_hash)
                check(headers.get("X-P2Play-Cover") == "embedded:album.mp3" and
                      headers.get("Content-Type") == "image/jpeg" and len(body) > 1000,
                      "the largest audio file's artwork wins after the largest video has no artwork")
            finally:
                mixed_session.pause() if hasattr(mixed_session, "pause") else None
                api_v1("DELETE", "/api/v1/torrents/" + mixed_hash)

    # Matroska codec_type=attachment remains supported alongside attached_pic streams.
    import shutil
    if has_ffmpeg and shutil.which("ffprobe"):
        matroska_dir = os.path.join(workdir, "matroska-attachment")
        os.makedirs(os.path.join(matroska_dir, "OneMovie"))
        source_video = os.path.join(matroska_dir, "OneMovie", "movie.mp4")
        source_ok = make_video(source_video)
        check(source_ok, "a source video for the single-MKV embedded cover test")
        attachment_ok = source_ok and make_video_with_matroska_cover_attachment(source_video, picture)
        check(attachment_ok, "a single MKV can be created with a Matroska image attachment")
        if attachment_ok:
            attachment_session, attachment_hash = seed(matroska_dir, 7814)
            try:
                status, added = api_v1("POST", "/api/v1/torrents", {
                    "link": "magnet:?xt=urn:btih:" + attachment_hash +
                            "&dn=OneMovie&x.pe=127.0.0.1:7814",
                    "title": "Single MKV embedded artwork"})
                check(status == 201, "the single-MKV embedded-art torrent is in the library")
                headers, body = wait_cover(attachment_hash)
                check(headers.get("X-P2Play-Cover", "").startswith("embedded:") and
                      headers.get("X-P2Play-Cover", "").endswith("movie.attached.mkv") and len(body) > 1000,
                      "the Matroska attachment is extracted as embedded artwork before any frame fallback")
                first_embedded_poster = body
                # Exercise the same path as the user's Update metadata action: remove the
                # automatically extracted poster, then queue a forced server refresh.
                status, dropped = api_v1("DELETE", "/api/v1/torrents/" + attachment_hash + "/cover")
                check(status == 200, "the current torrent cover can be cleared before metadata refresh")
                status, queued = api_v1("POST", "/api/v1/torrents/" + attachment_hash + "/metadata", {})
                check(status == 202, "Update metadata queues a server-owned refresh for the MKV torrent")
                if status == 202:
                    refresh_state = wait_metadata(attachment_hash)
                    refreshed_headers, refreshed_body = wait_cover(attachment_hash)
                    check(not refresh_state.get("updating", True) and
                          refreshed_headers.get("X-P2Play-Cover", "").startswith("embedded:") and
                          refreshed_headers.get("X-P2Play-Cover", "").endswith("movie.attached.mkv") and
                          refreshed_body == first_embedded_poster,
                          "Update metadata restores the same MKV embedded cover instead of replacing it with a frame")
                status, file_listing = api_v1("GET", "/api/v1/torrents/" + attachment_hash + "/files?wait=15")
                selected = next((x for x in file_listing.get("files", [])
                                 if x.get("path", "").endswith("movie.attached.mkv")), None)
                check(status == 200 and selected is not None and "index" in selected,
                      "the selected MKV is addressable by its native torrent index")
                if selected is not None:
                    file_index = selected["index"]
                    status, file_media = api_v1("GET", "/api/v1/torrents/" + attachment_hash +
                                                "/files/" + str(file_index) + "/metadata")
                    check(status == 200 and file_media.get("cover") is True,
                          "a selected-file GET probes and caches the MKV attachment on the P2Play server")
                    status, file_cover_headers, file_cover = poster_bytes(
                        "/api/v1/torrents/" + attachment_hash + "/files/" + str(file_index) + "/cover")
                    check(status == 200 and file_cover_headers.get("X-P2Play-Cover", "").startswith("embedded:"),
                          "the per-file cover endpoint serves the server-extracted MKV attachment")
            finally:
                attachment_session.pause() if hasattr(attachment_session, "pause") else None
                api_v1("DELETE", "/api/v1/torrents/" + attachment_hash)
    else:
        print("SKIP the single-MKV embedded-art test: ffmpeg or ffprobe is not here")

    # Confirm that the owner can explicitly retain or re-enable the default frame fallback.
    if not has_ffmpeg:
        print("SKIP the ffmpeg cover test: no ffmpeg")
        return
    status, frame_enabled = api_v1("PUT", "/api/v1/settings", {"settings": {"CoverProbe": True}})
    check(status == 200 and frame_enabled["settings"]["CoverProbe"] is True,
          "the owner can explicitly enable frame extraction after a setting change")
    bare = os.path.join(workdir, "bare")
    os.makedirs(os.path.join(bare, "OnlyVideo"))
    check(make_video(os.path.join(bare, "OnlyVideo", "feature.mp4")), "a video for the probe")
    session, seeded_bare = seed(bare, 7812)
    status, added = api_v1("POST", "/api/v1/torrents", {
        "link": "magnet:?xt=urn:btih:" + seeded_bare + "&dn=OnlyVideo&x.pe=127.0.0.1:7812",
        "title": "Only video"})
    check(status == 201, "the video-only torrent is in the library")
    headers, body = wait_cover(seeded_bare)
    check(headers.get("Content-Type") == "image/jpeg" and headers.get("X-P2Play-Cover") == "probe",
          "with no image inside, a frame of the video is the cover (ffmpeg probe)")
    check(len(body) > 1000, "the probed frame is a JPEG of the video")

    # A library removal no longer destroys the shared infohash cover cache.
    cached_before_remove = os.path.join(workdir, "covers", seeded + ".img")
    status, removed_library = api_v1("DELETE", "/api/v1/torrents/" + seeded)
    check(status == 200 and os.path.exists(cached_before_remove),
          "removing the last library entry retains the shared cover until TTL cleanup")


def wait_idle(page, seconds=30):
    """The page runs one request at a time (a busy flag); a click during it is dropped."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        if page.get_attribute("body", "aria-busy") is None:
            return True
        time.sleep(0.1)
    return False


def wait_text(page, selector, needle, seconds=30):
    """The page's CSP forbids evaluating strings (no unsafe-eval), so poll the DOM from here."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        if needle in page.inner_text(selector):
            return True
        time.sleep(0.2)
    return False


def ui_assets():
    with open(os.path.join(PLUGIN, "index.html"), encoding="utf-8") as source:
        page = source.read()
    with open(os.path.join(PLUGIN, "app.js"), encoding="utf-8") as source:
        app = source.read()
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "core", "api_p2play.cpp"), encoding="utf-8") as source:
        core_api = source.read()
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "core", "api_catalog.cpp"), encoding="utf-8") as source:
        catalog_api = source.read()
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "core", "provider_metadata.hpp"), encoding="utf-8") as source:
        provider_metadata = source.read()
    with open(os.path.join(PLUGIN, "style.css"), encoding="utf-8") as source:
        css = source.read()
    with open(os.path.join(PLUGIN, "lang", "en.json"), encoding="utf-8") as source:
        en = json.load(source)
    with open(os.path.join(PLUGIN, "lang", "ru.json"), encoding="utf-8") as source:
        ru = json.load(source)
    with open(os.path.join(PLUGIN, "info.yaml"), encoding="utf-8") as source:
        manifest = source.read()
    metadata_start = catalog_api.find(
        'if (get && n == 4 && at(3) == "metadata" && (get || m == "POST"))')
    metadata_end = catalog_api.find('if (get && n == 4 && (at(3) == "description"', metadata_start)
    metadata_route = catalog_api[metadata_start:metadata_end] if metadata_start >= 0 and metadata_end > metadata_start else ""
    check('m_mesh.record(at(2), record)' in metadata_route and
          'ProviderMetadata::lookup(' in metadata_route and 'record.tags' in metadata_route and
          'fetchUrl(url, maxBytes, bytes, type, failure)' in metadata_route and
          'addTemporary' not in metadata_route and 'coverRequest' not in metadata_route and
          'fileBytes' not in metadata_route and
          '"poster_url"' in metadata_route and '"imdb_rating"' in metadata_route,
          "catalog provider metadata is a read-only lookup over published tags with no torrent activation or file reads")
    check('inline bool lookup(const std::vector<std::string> &tags' in provider_metadata and
          'MeshIdentifierTag::parseIdentifierTag(tag, &identifier)' in provider_metadata and
          'parseIdentifierTagOrLegacy' not in provider_metadata and
          'safePosterUrl(suggestion.posterUrl)' in provider_metadata and
          'safePosterUrl(meta.posterUrl)' in provider_metadata and
          'url.rfind("https://", 0) != 0' in provider_metadata,
          "provider lookup accepts only strict typed IDs and exposes safe HTTPS poster origins")
    check("function isActiveTorrent(item)" in app and "state>=1&&state<=3" in app and
          "torrent-active-dot" in app and ".torrent-active-dot" in css and
          en.get("Active torrent") == "Active torrent" and ru.get("Active torrent") == "Активный торрент",
          "library active-torrent marker uses the active state and localized label")
    check('id="library-filter-disclosure"' in page and
          'id="library-filter-form"' in page and ">Apply</button>" not in page and
          'function saveLibraryFilterState()' in app and
          'function restoreLibraryFilterState()' in app and
          'expanded:!!(disclosure&&disclosure.open)' in app and
          'disclosure.open=saved.expanded' in app and
          'localStorage.setItem(libraryFilterStorageKey(),JSON.stringify(state))' in app and
          'addEventListener("input",function(){scheduleLibraryFilterApply(280);})' in app and
          '["library-mark","library-sort","library-order"].forEach' in app and
          'addEventListener("toggle",saveLibraryFilterState)' in app and
          'if(!SILO)restoreLibraryFilterState();' in app and
          'if(requestId!==libraryRequestSequence)return;' in app,
          "library filters persist their disclosure and values, auto-apply on changes and ignore stale results")

    # Verify the actual card metadata construction: the marker must precede the
    # size text and carry an accessible label (in addition to testing the predicate).
    marker_start = app.find("if(isActiveTorrent(item)){")
    marker_end = app.find("copy.append(title,meta);", marker_start)
    marker_block = app[marker_start:marker_end] if marker_start >= 0 and marker_end >= 0 else ""
    dot_position = marker_block.find("meta.append(dot)")
    size_position = marker_block.find("meta.append(document.createTextNode(bytes(item.size)")
    check(dot_position >= 0 and size_position > dot_position and
          'dot.setAttribute("role","img")' in marker_block and
          'dot.setAttribute("aria-label",tr("Active torrent"))' in marker_block,
          "Web-UI active dot precedes torrent size and exposes an accessible label")

    # Execute the exact production predicate (not a Python reimplementation) against
    # every documented state, plus missing and malformed values.
    predicate_start = app.find("function isActiveTorrent(item){")
    predicate_end = app.find("}", predicate_start)
    if predicate_start < 0 or predicate_end < 0:
        check(False, "Web-UI active-torrent predicate is present for state regression")
    else:
        active_predicate = app[predicate_start:predicate_end + 1]
        state_test = active_predicate + """
const cases = [
    [{state: 1}, true], [{state: 2}, true], [{state: 3}, true],
    [{state: 4}, false], [{state: 5}, false], [{state: 0}, false],
    [{}, false], [null, false], [{state: "invalid"}, false]
];
if (cases.some(([item, expected]) => isActiveTorrent(item) !== expected)) process.exit(1);
"""
        try:
            result = subprocess.run(["node", "-e", state_test], capture_output=True,
                                    text=True, timeout=10, check=False)
            check(result.returncode == 0,
                  "Web-UI marker is shown for states 1-3 and hidden for 0, 4, 5 and invalid state")
        except (OSError, subprocess.TimeoutExpired):
            check(False, "Node.js is available to run the Web-UI state regression")
    check('data-settings-view="preferences" class="active">General</button>' in page,
          "settings starts at the General section")
    check('id="setting-cover-mode"' in page and
          'CoverMode:"setting-cover-mode"' in app and
          'value="all"' in page and 'value="library"' in page and 'value="off"' in page and
          en.get("Temporary torrent activation") == "Temporary torrent activation" and
          ru.get("Temporary torrent activation") == "Временная активация торрентов" and
          "Provider metadata lookups by known IDs remain enabled." in en.get(
              "Controls temporary torrent activation and content reads for automatic cover extraction. Provider metadata lookups by known IDs remain enabled.", "") and
          "Поиск рейтингов и постеров по известным ID продолжает работать при любом режиме." in ru.get(
              "Controls temporary torrent activation and content reads for automatic cover extraction. Provider metadata lookups by known IDs remain enabled.", ""),
          "owner Server settings exposes the three live cover-extraction modes with localized guidance")
    check("file-summary-toggle" in app and "file-extra-grid" in app and
          'img.loading="lazy"' in app and
          '"/files/"+file.index+"/metadata"' in app and
          ".file-row-compact" in css and ".file-extra-actions" in css and
          en.get("Get data") == "Get data" and ru.get("Get data") == "Получить данные" and
          en.get("No embedded cover found.") == "No embedded cover found." and
          ru.get("No embedded cover found.") == "Встроенная обложка не найдена.",
          "torrent file rows are compact expandable spoilers with one-click metadata probing and lazy embedded covers")
    check("file-viewed" in app and 'isViewed?"eye-off":"eye"' in app and
          'isViewed?"Mark unviewed":"Mark watched"' in app and ".file-row.file-viewed" in css,
          "viewed file rows are shaded and watch-state controls use eye / eye-off icons")
    check('data-view="continue"' in page and '<circle cx="12" cy="12" r="9"></circle>' in page and
          "Playback history" in page and "/index.html" in manifest,
          "playback history navigation has an icon and the plugin manifest allows the canonical index route")
    check("function catalogTagLabel" in app and
          "tags.map(catalogTagLabel)" in app and
          ru.get("Movies") == "Фильмы" and ru.get("Cartoons") == "Мультфильмы" and
          ru.get("Documentaries") == "Документальные фильмы" and
          ru.get("Music") == "Музыка" and ru.get("Other") == "Прочее",
          "catalog tag names are localized in search results, tag filters and library cards")
    check("populateProviderEditor" in app and "detail-provider-save" in page and
          "detail-imdb-suggestions" in page and "providerIdsChanged" in core_api and
          "metadataRequest(hash)" in core_api,
          "existing library torrents expose editable provider IDs and queue rating/poster refresh when IDs change")
    check('placeholder.value=""' in app and 'tt[0-9]+' in app and
          "automatic-cover-note" in page and "admin-poster" in page and
          '$("automatic-cover-note").hidden=!!session.can_admin' in app,
          "IMDb suggestion placeholder cannot overwrite the ID and ordinary users see automatic cover lookup instead of poster upload")
    check("catalog-summary-toggle" in app and "catalog-details" in app and
          'names.get(key)||key.slice(0,12)' in app and "catalog-size" in css and
          'id="tag-suggestions"' in page and 'id="add-tag-suggestions"' in page and
          "loadTagSuggestions" in app and "knownTagValues" in app and 'host.tags()' in app and "/api/tags" in app,
          "search results disclose list provenance and metadata, show a prominent right-side size, and offer free-text tag suggestions")
    check("function compareTorrentFilesByIndex(a,b){" in app and
          ".slice().sort(compareTorrentFilesByIndex)" in app and
          "function catalogDisplayTitle(title){" in app and
          'add-modal-title").textContent=displayTitle||tr("Add a torrent")' in app and
          ".folder-row{min-height:46px;padding:10px 12px}" in css and
          ".file-summary-toggle{display:flex;align-items:center" in css and
          ".file-chevron{display:inline-flex;align-items:center;justify-content:center;align-self:center" in css and
          ".catalog-chevron{display:inline-flex;align-items:center;justify-content:center;align-self:center" in css and
          ".file-extra-actions button{display:flex;align-items:center;justify-content:center;text-align:center" in css and
          en.get("No media data loaded yet.") == "No media data loaded yet." and
          ru.get("No media data loaded yet.") == "Медиаданные ещё не загружены.",
          "file ordering, add-dialog title cleanup, disclosure alignment, folder padding, localization and centered actions are covered")
    media_i18n_keys = [
        "Format", "Duration", "Video", "Audio", "Subtitles", "Embedded cover",
        "No media data yet. Choose Get data to scan this file.",
        "No embedded cover found.", "No media data loaded yet.", "Files: ",
        "Folder · ", "Get data", "Play", "Copy stream link", "Mark watched",
        "Mark unviewed", "Reset progress", "Watched", "Not watched",
    ]
    check(all(en.get(key) == key and isinstance(ru.get(key), str) and ru.get(key)
              for key in media_i18n_keys) and
          all(token in app for token in [
              'tr("Format")', 'tr("Duration")', 'tr("Embedded cover")',
              'tr(pair[1])', 'tr("Files: ")', 'tr("Folder · ")',
              'function el(tag,value,cls){var n=document.createElement(tag);if(value!==undefined){n.textContent=tr(value)',
          ]),
          "expanded torrent file metadata, actions, durations and folder labels are localized in English and Russian")
    title_start = app.find("function catalogDisplayTitle(title){")
    sort_start = app.find("function compareTorrentFilesByIndex(a,b){")
    title_end = app.find("\n}", title_start)
    sort_end = app.find("\n}", sort_start)
    if min(title_start, sort_start, title_end, sort_end) < 0:
        check(False, "file ordering and catalog title helpers are present for behavior regression")
    else:
        behavior_test = app[title_start:title_end + 2] + "\n" + app[sort_start:sort_end + 2] + """
const hash = "0123456789abcdef0123456789abcdef01234567";
if (catalogDisplayTitle("Example title [" + hash + "]") !== "Example title") process.exit(1);
if (catalogDisplayTitle("Example title (" + hash + ")") !== "Example title") process.exit(1);
if (catalogDisplayTitle(hash) !== "") process.exit(1);
const sorted = [{index: 10}, {index: 2}, {index: 1}].sort(compareTorrentFilesByIndex);
if (sorted.map(x => x.index).join(",") !== "1,2,10") process.exit(1);
"""
        try:
            result = subprocess.run(["node", "-e", behavior_test], capture_output=True,
                                    text=True, timeout=10, check=False)
            check(result.returncode == 0,
                  "catalog titles strip appended infohashes and torrent files use numeric index order")
        except (OSError, subprocess.TimeoutExpired):
            check(False, "Node.js is available to run file ordering and add-title behavior regression")

    check('$("detail-heading").textContent=displayTitle||tr("Torrent details")' in app and
          'tr("Infohash")+": "+hash' in app and
          '["download_speed","Download speed","rate"]' in app and
          '["upload_speed","Upload speed","rate"]' in app and
          'value=formatRate(value)' in app and
          en.get("Infohash") == "Infohash" and ru.get("Infohash") == "Infohash" and
          ru.get("Download speed") == "Скорость загрузки" and
          ru.get("Upload speed") == "Скорость отдачи",
          "torrent details show the display title, keep infohash as metadata and localize human-readable transfer rates")
    rate_start = app.find("function bytes(n){")
    rate_end = app.find("\n", app.find("function formatRate(value){", rate_start))
    if rate_start < 0 or rate_end < 0:
        check(False, "bit-rate formatter helpers are present for behavior regression")
    else:
        rate_test = "function tr(value){return value;}\n" + app[rate_start:rate_end] + """
if (formatRate(0) !== "0 bit/s") process.exit(1);
if (formatRate(1) !== "8 bit/s") process.exit(1);
if (formatRate(1024) !== "8.19 kbit/s") process.exit(1);
if (formatRate(1048576) !== "8.39 Mbit/s") process.exit(1);
"""
        try:
            result = subprocess.run(["node", "-e", rate_test], capture_output=True,
                                    text=True, timeout=10, check=False)
            check(result.returncode == 0,
                  "torrent download and upload rates use bit/s, kbit/s and Mbit/s")
        except (OSError, subprocess.TimeoutExpired):
            check(False, "Node.js is available to run transfer-rate formatting regression")
    check('"detail-cover-refresh"' in page and
          'await native("/torrents/"+encodeURIComponent(currentHash)+"/metadata",{},"POST")' in app and
          "waitForProviderMetadata(currentHash,before,beforeRatings)" in app and
          "renderRatingMetadata(t)" in app and
          'img.src=coverUrl(hash)' in app,
          "Update metadata refreshes provider ratings and poster through the library metadata endpoint")
    check('.file-summary-actions button.icon-only{min-width:28px;min-height:28px;width:28px;height:28px' in css and
          '.file-extra{padding:7px 8px 10px 38px}' in css and
          '.file-extra-actions button{display:flex;align-items:center;justify-content:center;text-align:center' in css,
          "file actions stay compact in summary rows and receive centered expanded controls with bottom spacing")
    check('id="theme-select"' not in page and 'id="language-select-settings"' not in page and
          "theme-select" not in app and "language-select-settings" not in app,
          "theme and language controls are not duplicated in Settings")
    check("statusTimer" in app and "clearTimeout" in app and "setTimeout" in app and
          "#status.visible" in css and 'aria-hidden="true"' in page,
          "status notifications auto-dismiss and remain hidden otherwise")
    check('status("Lists loaded.")' not in app and
          'status("Search subscribed catalogs.")' not in app and
          'status("Loading library…")' not in app and
          'status(filtered+' not in app and 'status(list.length+' not in app,
          "routine navigation and loading do not create notifications")
    check('tr("Files: ")' in app and 'tr("files")' not in app and "Files: " in ru,
          "file counts keep the number after a localized label")
    check("No lists subscribed." in ru and "No public lists available." in ru and
          ru.get("General") == "Основные",
          "list empty states and General are translated")
    check('tr(discovery?"No public lists available.":"No lists subscribed.")' in app and
          'tr("Subscribe")' in app and 'tr(SILO?"Request refresh":"Refresh list")' in app and
          'tr("Configure")' in app and 'tr("Unsubscribe")' in app and
          'l.description||tr("No description")' in app and
          'tr("Version ")+String(l.seq||0)' in app and
          'tr("Nodes with a copy: ")+count' in app and
          all(key in ru for key in ["Subscribe", "Request refresh", "Refresh list", "Configure",
                                    "Unsubscribe", "Nodes with a copy: ", "No description", "Version "]),
          "list descriptions, versions, holder counts and management actions are localized")
    check('class="account-avatar button-icon"' in page and 'class="button-icon"' in page,
          "user and search actions have vector icons")


def catalog_tag_search():
    """Exercise provider-ID filtering and tag-first fallback through the HTTP API."""
    pubkey = call("/api/v1/publish", {"name": "Typed ID search regression", "description": "API test"})["pubkey"]
    rows = [
        {
            "ih": "d" * 40,
            "title": "Мультфильм Ёжик (1975)",
            "tags": ["category:cartoon", "id:imdb:tt0099558", "id:imdb:tt12",
                     "id:kinopoisk:7129031", "id:kinopoisk:7129032"],
        },
        {
            "ih": "f" * 40,
            "title": "Literal IMDb-looking tag",
            "tags": ["category:tt0099558"],
        },
        {
            "ih": "a" * 40,
            "title": "Literal numeric tag",
            "tags": ["category:7129031"],
        },
    ]
    for row in rows:
        req = urllib.request.Request(
            request_url(f"/api/v1/publish/{pubkey}/records"),
            method="POST",
            data=json.dumps(row, ensure_ascii=False).encode(),
        )
        req.add_header("Authorization", "Bearer " + OWNER_TOKEN)
        urllib.request.urlopen(req, timeout=30).read()
    call(f"/api/v1/publish/{pubkey}/release", {})

    # Provider identifiers are stored only in their typed namespace. Bare values
    # remain a deliberate search convenience, not an accepted stored tag format.
    for tag in ("tt12", "id:imdb:tt0099558"):
        status, found = api_v1("GET", "/api/v1/catalog/search?tag=" + urllib.parse.quote(tag))
        check(status == 200 and any(row.get("hash", row.get("ih")) == "d" * 40
                                    for row in found.get("results", [])),
              "catalog tag search finds the IMDb release by " + tag)
    for tag in ("7129032", "id:kinopoisk:7129031"):
        status, found = api_v1("GET", "/api/v1/catalog/search?tag=" + urllib.parse.quote(tag))
        check(status == 200 and any(row.get("hash", row.get("ih")) == "d" * 40
                                    for row in found.get("results", [])),
              "catalog tag search finds the Kinopoisk release by " + tag)

    # If an ordinary tag with the same spelling exists, it wins over a
    # bare ID interpretation: the result set must not mix categories and IDs.
    for tag, category_hash in (("tt0099558", "f" * 40), ("7129031", "a" * 40)):
        status, found = api_v1("GET", "/api/v1/catalog/search?tag=" + urllib.parse.quote(tag))
        hashes = {row.get("hash", row.get("ih")) for row in found.get("results", [])}
        check(status == 200 and hashes == {category_hash},
              "catalog tag search takes priority over an IMDb/Kinopoisk-looking value " + tag)

    # A catalog record without provider identifiers must be a cheap read-only
    # metadata miss: no remote provider lookup, torrent activation or library write.
    plain_hash = "e" * 40
    req = urllib.request.Request(
        request_url(f"/api/v1/publish/{pubkey}/records"),
        method="POST",
        data=json.dumps({
            "ih": plain_hash,
            "title": "Metadata-free catalog regression",
            "tags": ["category:cartoon"],
        }).encode(),
    )
    req.add_header("Authorization", "Bearer " + OWNER_TOKEN)
    urllib.request.urlopen(req, timeout=30).read()
    call(f"/api/v1/publish/{pubkey}/release", {})
    before = call("/api/v1/library/torrents").get("torrents", [])
    status, metadata = api_v1("GET", f"/api/v1/catalog/{plain_hash}/metadata")
    after = call("/api/v1/library/torrents").get("torrents", [])
    check(status == 200 and metadata.get("available") is False and
          metadata.get("imdb_rating") == 0 and metadata.get("kinopoisk_rating") == 0,
          "catalog metadata endpoint returns an empty result without provider IDs")
    check({row.get("hash") for row in before} == {row.get("hash") for row in after} and
          not any(row.get("hash") == plain_hash for row in after),
          "read-only catalog metadata lookup does not add a torrent to the owner library")


def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(request_url("/"))
        check(page.url.endswith("/ui/"), "the browser at /ui/")
        page.wait_for_selector("#login-view:not([hidden])")
        page.fill("#password", OWNER_PASSWORD)
        page.click("#login-form button")
        page.wait_for_selector("#library-view:not([hidden])")
        check(not page.locator("#library-tab").is_hidden(), "core-host exposes the Library tab")
        check(page.title() == "P2Play", "logged in on the page")
        check("Library" in page.inner_text("#library-view"), "native UI opens the library by default")
        check(page.locator("#account-menu-wrap").is_visible() and
              page.locator("#identity-role").inner_text() == "Owner",
              "the account menu shows the username with its translated role")
        page.click("#account-menu-trigger")
        check(page.locator("#logout").is_visible(), "account menu exposes the logout action")
        page.click("#account-menu-trigger")
        page.select_option("#language-select", "ru")
        check(wait_text(page, "#library-heading", "Библиотека"), "Russian UI locale is applied")
        check(wait_text(page, "#identity-role", "Владелец"), "the account role is translated in Russian")
        wait_idle(page)
        page.select_option("#language-select", "en")
        check(wait_text(page, "#library-heading", "Library"), "English UI locale can be restored")
        wait_idle(page)
        page.click("#theme-toggle")
        wait_idle(page)
        check(page.locator("html").get_attribute("data-theme") == "dark", "dark theme can be enabled")
        page.click("#theme-toggle")
        wait_idle(page)
        check(page.locator("html").get_attribute("data-theme") == "auto", "automatic theme can be selected")
        page.click("#theme-toggle")
        wait_idle(page)
        check(page.locator("html").get_attribute("data-theme") == "light", "light theme can be restored")
        page.click("#search-tab")
        page.wait_for_selector("#search-view:not([hidden])")
        page.fill("#query", "ежик")
        page.click("#search-form button")
        page.wait_for_selector("#results .row")
        check("Ёжик" in page.inner_text("#results"), "found in Cyrillic, ё as е")
        check("Files:" not in page.inner_text("#results .catalog-meta"),
              "catalog search omits an unknown file count")
        check("List: UI list" in page.inner_text("#results .catalog-sources") and
              "Shard: default" in page.inner_text("#results .catalog-sources"),
              "search shows the list name and the merged record shard")
        page.select_option("#language-select", "ru")
        check(wait_text(page, "#results .catalog-sources", "Шард: default") and
              "Список: UI list" in page.inner_text("#results .catalog-sources"),
              "existing catalog results are relabeled in Russian")
        wait_idle(page)
        page.select_option("#language-select", "en")
        check(wait_text(page, "#results .catalog-sources", "Shard: default"),
              "English catalog labels can be restored")
        wait_idle(page)
        page.click("#results .row button")
        page.wait_for_selector("#results .row button:disabled")
        check(any(t["hash"] == ih for t in call("/api/v1/torrents")["torrents"]), "added: in the owner's library")
        wait_idle(page)
        page.click("[data-view=library]")
        page.wait_for_selector("#library-view:not([hidden])")
        page.click("#add-open")
        page.wait_for_selector("#add-modal:not([hidden])")
        page.click("#add-search-open")
        page.fill("#add-query", "ежик")
        page.click("#add-search-form button[type=submit]")
        check(wait_text(page, "#add-search-results", "Ёжик"), "catalog search is available inside the add dialog")
        check("List: UI list" in page.inner_text("#add-search-results .catalog-sources") and
              "Shard: default" in page.inner_text("#add-search-results .catalog-sources") and
              "Files:" not in page.inner_text("#add-search-results .catalog-meta"),
              "the add dialog uses the same catalog metadata presentation")
        page.click("#add-search-results .row button")
        check(page.locator("#add-modal").is_visible() and page.locator("#add-form-panel").is_visible(),
              "selecting a catalog result returns to the parent add dialog")
        page.fill("#library-link", "magnet:?xt=urn:btih:" + "e" * 40)
        page.fill("#library-title", "Browser Library Entry")
        page.fill("#library-new-mark", "Browser")
        page.set_input_files("#library-poster-file", {
            "name": "browser-poster.png", "mimeType": "image/png", "buffer": png_bytes(24, 16)
        })
        wait_idle(page)
        page.click("#library-add-form button[type=submit]")
        page.wait_for_selector("#add-modal", state="hidden")
        check(wait_text(page, "#library-rows", "Browser Library Entry"),
              "the new library entry appears in the list")
        check(page.locator("#library-filter-count").inner_text() == "(2/2)",
              "the filter disclosure shows filtered and total counts")
        check(page.locator("#library-pager").is_hidden(),
              "single-page libraries do not show pagination controls")
        check("Browser Library Entry" in page.inner_text("#library-rows"),
              "browser Library tab adds a magnet to the user library")
        custom_row = page.locator("#library-rows .library-row").filter(has_text="Browser Library Entry")
        check(custom_row.locator("img.cover-thumb").count() == 1 and
              custom_row.locator("img.cover-thumb").get_attribute("src").endswith("/poster"),
              "a user-selected poster is the library card image")
        check(custom_row.locator(".torrent-active-dot").count() == 1,
              "an active native-library torrent shows the small green card marker")
        page.locator("#library-rows .library-row").filter(has_text="Browser Library Entry").locator("button").filter(has_text="Details / files").click()
        page.wait_for_selector("#torrent-detail:not([hidden])")
        check(page.locator("#detail-cover-refresh").is_visible(), "the torrent detail offers a cover refresh")
        page.click("#detail-close")
        page.wait_for_selector("#torrent-detail", state="hidden")
        wait_idle(page)
        library_row = page.locator("#library-rows .library-row").filter(has_text="Browser Library Entry")
        library_row.locator("h3.torrent-title").click()
        title_editor = library_row.locator("input.title-editor")
        title_editor.fill("Edited Browser Entry")
        with page.expect_response(lambda response: response.request.method == "PUT" and "/api/v1/torrents/" in response.url):
            title_editor.press("Enter")
        edited_row = page.locator("#library-rows .library-row").filter(has_text="Edited Browser Entry")
        mark_editor = edited_row.locator("input.mark-editor")
        mark_editor.fill("Edited mark, Another mark")
        with page.expect_response(lambda response: response.request.method == "PUT" and "/api/v1/torrents/" in response.url):
            mark_editor.press("Tab")
        check(wait_text(page, "#library-rows", "Edited Browser Entry"),
              "the title is saved with Enter from inline editing")
        edited_row = page.locator("#library-rows .library-row").filter(has_text="Edited Browser Entry")
        check(edited_row.locator("button").count() == 2 and
              edited_row.locator("button").nth(0).inner_text() == "Remove" and
              edited_row.locator("button").nth(1).inner_text() == "Details / files",
              "the compact torrent card keeps only Remove and Details actions")
        check(edited_row.locator("input.mark-editor").input_value() == "Edited mark, Another mark",
              "user marks are saved on blur or Enter without a save button")
        page.wait_for_function("""() => {
            const values = Array.from(document.querySelectorAll("#library-mark option"))
                .map(option => option.value);
            return values.includes("Edited mark") && values.includes("Another mark");
        }""")
        filter_values = page.locator("#library-mark option").evaluate_all(
            "(options) => options.map(option => option.value)")
        check("Edited mark" in filter_values and "Another mark" in filter_values,
              "editing one torrent's marks refreshes the library filter options")
        
        filter_disclosure = page.locator("#library-filter-disclosure")
        check(not filter_disclosure.evaluate("(node) => node.open"),
              "the library filter disclosure starts collapsed")
        check(page.locator("#library-filter-form button[type=submit]").count() == 0,
              "the library filters do not require an Apply button")
        filter_disclosure.locator("summary").click()
        page.fill("#library-query", "Edited Browser Entry")
        page.wait_for_function(
            "document.querySelector('#library-filter-count').textContent === '(1/2)'")
        page.select_option("#library-mark", "Edited mark")
        page.select_option("#library-sort", "title")
        page.select_option("#library-order", "asc")
        page.wait_for_function("""() => {
            const state = JSON.parse(localStorage.getItem('p2play.libraryFilters.' + document.querySelector('#identity-name').textContent) || '{}');
            return state.query === 'Edited Browser Entry' &&
                   state.mark === 'Edited mark' && state.sort === 'title' &&
                   state.order === 'asc' && state.expanded === true;
        }""")
        page.reload()
        page.wait_for_selector("#library-view:not([hidden])")
        page.wait_for_function(
            "document.querySelector('#library-filter-count').textContent === '(1/2)'")
        check(page.locator("#library-query").input_value() == "Edited Browser Entry" and
              page.locator("#library-mark").input_value() == "Edited mark" and
              page.locator("#library-sort").input_value() == "title" and
              page.locator("#library-order").input_value() == "asc" and
              filter_disclosure.evaluate("(node) => node.open"),
              "the library filter values and expanded state survive a page reload")
        check("Edited Browser Entry" in page.inner_text("#library-rows"),
              "the restored library filters are applied without a submit action")

        page.fill("#library-query", "")
        page.select_option("#library-mark", "")
        page.select_option("#library-sort", "date")
        page.select_option("#library-order", "desc")
        page.wait_for_function(
            "document.querySelector('#library-filter-count').textContent === '(2/2)'")
        filter_disclosure.locator("summary").click()
        page.wait_for_function("""() => {
            const user = document.querySelector('#identity-name').textContent;
            const state = JSON.parse(localStorage.getItem('p2play.libraryFilters.' + user) || '{}');
            return state.expanded === false;
        }""")
        page.reload()
        page.wait_for_selector("#library-view:not([hidden])")
        page.wait_for_function(
            "document.querySelector('#library-filter-count').textContent === '(2/2)'")
        check(not filter_disclosure.evaluate("(node) => node.open"),
              "the collapsed filter state also survives a page reload")
        page.locator("#library-rows .library-row").filter(has_text="Edited Browser Entry").locator("button").filter(has_text="Details / files").click()
        page.wait_for_selector("#torrent-detail:not([hidden])")
        page.wait_for_selector("#torrent-files")
        check("files" in page.inner_text("#torrent-detail").lower(),
              "browser displays torrent detail and file-management panel")
        wait_idle(page)
        page.click("#settings-open")
        page.wait_for_selector("#settings-modal:not([hidden])")
        page.click("[data-settings-view=server]")
        page.wait_for_selector("#server-view:not([hidden])")
        # the storage and catalog cache controls loadServer() fills in; a missing input broke the
        # whole tab with a script error before
        check(page.evaluate("document.querySelector('#setting-disk-cache-enabled').checked") is not None,
              "the server tab shows the disk cache switch")
        check(page.locator("#setting-cache-lists").count() == 0,
              "the server tab no longer offers the retired full-RAM catalog index")
        check(page.locator("#disk-cache-size-control").is_hidden(),
              "the disk cache size slider is hidden when disk cache is disabled")
        page.check("#setting-disk-cache-enabled")
        check(page.locator("#disk-cache-size-control").is_visible(),
              "enabling disk cache reveals its size slider")
        page.fill("#setting-readahead", "88")
        wait_idle(page)
        page.click("#server-form button")
        check(wait_text(page, "#status", "Settings saved"),
              "the server tab reports the saved settings")
        wait_idle(page)
        page.click("[data-settings-view=users]")
        page.wait_for_selector("#users-view:not([hidden])")
        page.fill("#new-user-name", "browser-user")
        page.fill("#new-user-password", "browser-password")
        wait_idle(page)
        page.click("#user-add-form button")
        check(wait_text(page, "#users-rows", "browser-user"), "the new user appears in the list")
        wait_idle(page)
        new_user = page.locator("#users-rows .user-row").filter(has_text="browser-user")
        new_user.locator("button").filter(has_text="Reset password").click()
        page.wait_for_selector("#dialog-modal:not([hidden])")
        page.fill("#dialog-input", "browser-password-updated")
        page.click("#dialog-accept")
        page.wait_for_selector("#dialog-modal", state="hidden")
        wait_idle(page)
        page.click("#settings-close")
        page.wait_for_selector("#settings-modal", state="hidden")
        page.click("#continue-tab")
        page.wait_for_selector("#continue-view:not([hidden])")
        wait_idle(page)
        page.wait_for_selector("#continue-rows .row")
        check("one.bin" in page.inner_text("#continue-rows"),
              "Continue Watching renders the current user's history from /history")
        page.click("#settings-open")
        page.wait_for_selector("#settings-modal:not([hidden])")
        page.click("[data-settings-view=lists]")
        page.wait_for_selector("#lists-view:not([hidden])")
        page.wait_for_selector("#lists .row")
        check("UI list" in page.inner_text("#lists"), "the lists view")
        check(not errors, "no script errors: " + "; ".join(errors))
        b.close()


def main():
    daemon = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else "build-linux/src/app/p2playd")
    root = tempfile.mkdtemp(prefix="p2play-ui-")
    proc = start_daemon(daemon, root)
    try:
        status, headers, _ = get("/", {"Accept": "text/html,application/xhtml+xml"})
        check(status == 302 and headers.get("Location") == "/ui/", "a browser at / goes to /ui/")
        status, _, body = get("/")
        check(status == 200 and json.loads(body)["name"] == "P2Play", "a client at / gets the node's card")
        check(get("/ui")[0] == 301, "/ui to /ui/")
        for path, name in (("/ui/", "index.html"), ("/ui/index.html", "index.html"), ("/ui/app.js", "app.js"),
                           ("/ui/style.css", "style.css"), ("/ui/lang/en.json", "lang/en.json"),
                           ("/ui/lang/ru.json", "lang/ru.json")):
            status, headers, body = get(path)
            with open(os.path.join(PLUGIN, name), "rb") as f:
                same = f.read() == body
            check(status == 200 and same and "frame-ancestors" in headers.get("Content-Security-Policy", "")
                  and headers.get("X-Content-Type-Options") == "nosniff", path + ": the plugin's " + name)
        check(get("/ui/service.js")[0] == 404 and get("/ui/info.yaml")[0] == 404, "the plugin's server side not served")
        ui_assets()
        check(get("/api/v1/system/version")[0] == 200 and
              json.loads(get("/api/v1/system/version")[2])["name"] == "P2Play",
              "native public P2Play identity is available without MatriX")
        matrix_status, matrix_headers, _ = get("/torrents", {"Authorization": "Basic dGVzdDp0ZXN0"})
        check(matrix_status == 404 and "WWW-Authenticate" not in matrix_headers,
              "MatriX routes and Basic challenge are removed")
        check(get("/echo")[0] == 404, "MatriX discovery route is removed")
        check(get("/api/v1/auth/me")[0] == 401, "the API behind the page asks a login")
        native_library()
        catalog_tag_search()
        posters()
        covers(root)
        if "--browser" in sys.argv:
            browser()
        print("PASS")
    finally:
        try:
            stop_daemon(proc)
        finally:
            shutil.rmtree(root, ignore_errors=True)
    prefixed_server_test(daemon)


def prefixed_server_test(daemon):
    global HTTP_PREFIX
    HTTP_PREFIX = "/some_sub_dir/more_path/ololo"
    with tempfile.TemporaryDirectory(prefix="p2play-prefix-") as root:
        proc = start_daemon(daemon, root, HTTP_PREFIX)
        try:
            status, _, body = get("/api/v1/system/ping")
            check(status == 200 and json.loads(body)["status"] == "ok",
                  "multi-level base path routes the native API")
            check(get("/api/v1/system/ping", prefixed=False)[0] == 404,
                  "native API is not exposed outside the configured base path")
            check(get("/some_sub_dir/api/v1/system/ping", prefixed=False)[0] == 404,
                  "partial base path does not expose nested API routes")
            check(get("/ui/")[0] == 200,
                  "web UI is served below the configured base path")
            check(get("/ui/", prefixed=False)[0] == 404,
                  "web UI is not exposed at the unprefixed path")
            status, headers, _ = get("/ui")
            check(status == 301 and headers.get("Location") == HTTP_PREFIX + "/ui/",
                  "UI redirect preserves the configured base path")
            status, body = api_v1("POST", "/api/v1/auth/login",
                                  {"username": "owner", "password": OWNER_PASSWORD})
            check(status == 200, "login works below the configured base path")
            req = urllib.request.Request(request_url("/api/v1/auth/login"),
                                         data=json.dumps({"username": "owner", "password": OWNER_PASSWORD}).encode(),
                                         method="POST", headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as response:
                cookie = response.headers.get("Set-Cookie", "")
            check("Path=" + HTTP_PREFIX in cookie,
                  "authentication cookie is scoped to the configured base path")

            piece = hashlib.sha1(b"x").digest()
            info = (b"d6:lengthi1e4:name7:one.bin" +
                    b"12:piece lengthi16384e6:pieces20:" + piece + b"e")
            torrent_file = b"d4:info" + info + b"e"
            body, content_type = multipart({"title": "Prefixed share"}, "one.torrent", torrent_file)
            status, uploaded = api_v1("POST", "/api/v1/torrents", body,
                                      content_type=content_type)
            file_hash = uploaded["torrent"]["hash"] if uploaded and uploaded.get("torrent") else ""
            check(status == 201 and len(file_hash) == 40,
                  "multipart torrent upload works below the configured base path")
            status, shared = api_v1("POST", "/api/v1/torrents/" + file_hash + "/files/0/share", {})
            check(status == 200 and shared["url"].startswith(
                HTTP_PREFIX + "/api/v1/torrents/" + file_hash + "/files/0/stream?token="),
                "generated stream share URL includes the full configured base path")
            status, _ = api_v1("DELETE", "/api/v1/torrents/" + file_hash)
            check(status == 200, "prefixed base-path test removes its temporary torrent")
        finally:
            stop_daemon(proc)
    HTTP_PREFIX = ""


if __name__ == "__main__":
    main()
