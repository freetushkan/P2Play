#!/usr/bin/env python3
"""Small, deterministic tests for the review-first catalog grabber."""
from __future__ import annotations

import argparse
import io
import json
import lzma
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.parse
import unittest
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parent))
import grabber_lib as g
import grabber_inventory as gi
import grabber_templates as gt
import grabber_adapters as ga
import p2play_publisher as pp
import publish_lists as publish_wrapper
import rutracker_description_samples as rutracker_samples
from identifier_tags import parse_identifier_tag


class GrabberTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="p2play-grabber-test-")
        self.root = Path(self.temp.name)
        self.repo = self.root / "csv-repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", str(self.repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "grabber-test@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Grabber Test"], check=True)
        self.csv_path = self.repo / "torrents.csv"
        fixtures = Path(__file__).resolve().parent.parent / "fixtures" / "grabber"
        self.csv_path.write_bytes((fixtures / "torrents.csv").read_bytes())
        subprocess.run(["git", "-C", str(self.repo), "add", "torrents.csv"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "fixture"], check=True, capture_output=True)

        fixtures = Path(__file__).resolve().parent.parent / "fixtures" / "grabber"
        self.rutor_json = json.loads((fixtures / "rutor.json").read_text(encoding="utf-8"))
        self.rutor_path = self.root / "rutor.ls"
        self.write_rutor()
        self.rutracker_xml = (fixtures / "rutracker.xml").read_bytes()
        self.rutracker_path = self.root / "rutracker-20261031.xml.xz"
        self.rutracker_path.write_bytes(lzma.compress(self.rutracker_xml))
        self.torznab_caps = (fixtures / "torznab-caps.xml").read_bytes()
        self.torznab_feed = (fixtures / "torznab-feed.xml").read_bytes()
        self.profile = self.root / "profile.json"
        self.write_profile()
        self.full = self.root / "work" / "catalog-full.ndjson"
        self.delta = self.root / "work" / "catalog-delta.ndjson"
        self.report = self.root / "work" / "report.json"
        self.state = self.root / "work" / "grabber.sqlite3"
        self.dump = self.root / "work" / "categories"

    def tearDown(self):
        self.temp.cleanup()

    def write_rutor(self):
        raw = json.dumps(self.rutor_json, ensure_ascii=False).encode("utf-8")
        encoder = zlib.compressobj(level=9, wbits=-15)
        self.rutor_path.write_bytes(encoder.compress(raw) + encoder.flush())

    def test_progress_reports_stage_eta(self):
        from contextlib import redirect_stderr
        from unittest.mock import patch
        from grabber_progress import Progress
        output = io.StringIO()
        with redirect_stderr(output), patch("grabber_progress.time.monotonic", side_effect=[0, 5, 15]):
            progress = Progress("inventory")
            self.assertEqual(progress.interval, 10)
            progress.stage("rutracker: scanning XML", 20, 60)
            progress.update(25, 100, "bytes")
            progress.emit()
        self.assertIn("[inventory ~30.0%] rutracker: scanning XML", output.getvalue())
        self.assertIn("stage 25.0% (25/100 bytes) | stage ETA ~30s", output.getvalue())
        self.assertIn("overall ETA unknown", output.getvalue())

    def test_progress_heartbeat_during_opaque_work(self):
        from unittest.mock import patch
        from grabber_progress import Progress, stage
        seen = threading.Event()
        progress = Progress("inventory", interval=.001)
        with patch.object(progress, "emit", side_effect=seen.set) as emit:
            with self.assertRaisesRegex(RuntimeError, "fixture failure"):
                with progress:
                    stage("calculating source intersections", 96, 98)
                    self.assertTrue(seen.wait(2))
                    raise RuntimeError("fixture failure")
            self.assertTrue(emit.called)
            self.assertFalse(progress.done)
            self.assertFalse(progress.thread.is_alive())

    def test_inventory_cli_progress_preserves_json_stdout(self):
        self.write_profile()
        command = [sys.executable, "-I", str(Path(__file__).with_name("grabber.py")),
                   "inventory", "--profile", str(self.profile), "--report", str(self.root / "report.json")]
        for flags in ([], ["--no-progress"]):
            result = subprocess.run(command + flags, check=True, text=True, capture_output=True)
            self.assertEqual(json.loads(result.stdout)["status"], "complete")
            if flags:
                self.assertEqual(result.stderr, "")
            else:
                self.assertIn("[inventory 100%] finished | ETA 0s", result.stderr)

    def write_profile(self, csv_enabled=True, rutor_enabled=True):
        config = {
            "version": 1,
            "publisher": {
                "category_map": {"Movies": "movie"},
                "shard_policy": {"default": "default", "category_map": {"movie": "films"}},
            },
            "sources": [
                {"id": "torrents-csv-data", "type": "csv", "enabled": csv_enabled,
                 "priority": 10, "repo": str(self.repo), "data_file": "torrents.csv",
                 "filters": {"title_regex": {"mode": "any", "include": [r"\.(?:mkv|mp4)$"], "exclude": []}}},
                {"id": "rutor", "type": "rutor", "enabled": rutor_enabled,
                 "priority": 20, "path": str(self.rutor_path), "size_unit": "binary"},
            ],
        }
        self.profile.write_text(json.dumps(config), encoding="utf-8")

    def run_once(self):
        return g.run_grabber(self.profile, self.full, self.delta, self.report, self.state, self.dump)

    def start_http_server(self, handler_class):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_class)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        def stop_server():
            server.shutdown()
            worker.join(timeout=5)
            server.server_close()
        self.addCleanup(stop_server)
        return server

    def read_rows(self, path):
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_rutracker_groups_use_ids_and_partition_live_deleted_sizes(self):
        state = g.State(self.state)
        try:
            source = {"id": "rutracker", "category_groups": {
                "Movie": [100, "101"], "Music": [200], "Empty": [300],
                "<script>unsafe</script>": [400]}}
            data = [
                ("1", "100", 10, False), ("2", "101", None, False),
                ("3", "200", 0, False), ("4", "200", 999, True),
                ("5", "999", 20, False), ("6", None, 50, True),
                ("7", None, None, False), ("8", "400", 5, False),
            ]
            for digit, forum_id, size, deleted in data:
                record = {"del" if deleted else "ih": digit * 40}
                if size is not None:
                    record["size"] = size
                provenance = {"forum_id": forum_id} if forum_id else {}
                state.db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                                 ("rutracker", digit * 40, 30, g._json(record),
                                  '["Misleading shared label"]', "test", "test", g._json(provenance)))
            gi._prepare_rutor_identifier_index(state, include_ids=True)
            summary = gi._rutracker_group_summary(state, source, {})
            groups = {r["name"]: r for r in summary["groups"]}
            self.assertEqual(groups["Movie"]["forum_count"], 2)
            self.assertGreater(groups["Movie"]["catalog_ndjson_bytes"], 0)
            self.assertGreater(groups["Movie"]["catalog_zlib_estimate_bytes"], 0)
            self.assertEqual(groups["Empty"]["catalog_ndjson_bytes"], 0)
            self.assertEqual(groups["Movie"]["records"], 2)
            self.assertEqual(groups["Movie"]["records_with_size"], 1)
            self.assertEqual(groups["Movie"]["records_without_size"], 1)
            self.assertEqual(groups["Movie"]["torrent_size_bytes"], 10)
            self.assertEqual(groups["Music"]["records"], 1)
            self.assertEqual(groups["Music"]["deleted_topics"], 1)
            self.assertEqual(groups["Music"]["records_with_size"], 1)
            self.assertEqual(groups["Music"]["torrent_size_bytes"], 0)
            self.assertEqual(groups["Empty"]["records"], 0)
            ungrouped = summary["ungrouped"]
            self.assertEqual(ungrouped["records"], 2)
            self.assertEqual(ungrouped["deleted_topics"], 1)
            self.assertEqual(ungrouped["torrent_size_bytes"], 20)
            self.assertEqual(sum(g["records"] for g in summary["groups"]) + ungrouped["records"], 6)
            html = gi._render_html({"sources": {"rutracker": {"type": "rutracker", "metrics": {"unique_infohashes": 8},
                                          "category_group_summary": summary}}})
            self.assertIn("&lt;script&gt;unsafe&lt;/script&gt;", html)
            self.assertNotIn("<script>unsafe</script>", html)
            self.assertIn("Other", html)
            no_rules = gi._rutracker_group_summary(state, {"id": "rutracker"}, {})
            self.assertEqual(no_rules["groups"], [])
            self.assertEqual(no_rules["ungrouped"]["records"], 6)
            self.assertEqual(no_rules["ungrouped"]["deleted_topics"], 2)
            anime = gi._rutracker_group_summary(state, {"id": "rutracker",
                "category_groups": {"Anime": ["100", "101"]}}, {})
            self.assertEqual(anime["groups"][0]["name"], "Anime")
            self.assertEqual(anime["groups"][0]["records"], 2)
        finally:
            state.close()

    def test_rutracker_group_summary_json_html_and_cached_regrouping(self):
        source = {"id": "rutracker", "type": "rutracker", "enabled": True,
                  "path": str(self.rutracker_path), "category_groups": {
                      "Movie": ["100"], "Music": ["200"]}}
        config = {"version": 1, "sources": [source]}
        root = self.root / "inventory"
        def inventory():
            self.profile.write_text(json.dumps(config))
            return gi.run_inventory(self.profile, root / "report.json", root / "state.sqlite3")
        report = inventory()
        first = report["sources"]["rutracker"]
        self.assertEqual(first["status"], "success")
        native = first["categories"]
        self.assertEqual([c["name"] for c in native], ["Movies"])
        summary = first["category_group_summary"]
        self.assertEqual(summary["groups"][0]["records"], 1)
        self.assertEqual(summary["groups"][0]["deleted_topics"], 1)
        self.assertEqual(summary["groups"][1]["records"], 0)
        per_source = json.loads((root / "categories/rutracker.json").read_text())
        self.assertEqual(per_source["category_group_summary"], summary)
        serialized = json.loads((root / "report.json").read_text())
        self.assertEqual(serialized["sources"]["rutracker"]["category_group_summary"], summary)
        html = Path(report["html_report"]).read_text()
        self.assertIn("Category summary", html)
        self.assertIn("Category / forum", html)
        self.assertEqual(inventory()["sources"]["rutracker"]["status"], "unchanged")
        # Regroup disabled cached data; XML cannot be opened, native rows are untouched.
        source["enabled"] = False
        source["path"] = "/nonexistent/not-read.xml"
        source["category_groups"] = {"Music": [100], "Movie": [200]}
        repeated = inventory()["sources"]["rutracker"]
        self.assertEqual(repeated["status"], "disabled")
        self.assertEqual(repeated["categories"], native)
        self.assertEqual(repeated["category_group_summary"]["groups"][0]["records"], 1)
        self.assertEqual(repeated["category_group_summary"]["groups"][0]["deleted_topics"], 1)
        source["id"] = "empty-rutracker"
        empty = inventory()["sources"]["empty-rutracker"]["category_group_summary"]
        self.assertTrue(all(g["records"] == g["deleted_topics"] == 0 for g in empty["groups"]))

    def test_all_source_summaries_anime_and_hidden_disabled_cache(self):
        example = json.loads((Path(__file__).parent / "grabber-profile.example.json").read_text())
        csv = example["sources"][0]
        csv.update(enabled=True, path=str(self.csv_path))
        self.csv_path.write_text("infohash,name,size_bytes\n" + "a" * 40 +
            ",[SubsPlease] Example 1080p AAC.mkv,100\n" + "b" * 40 +
            ",Film x264 AAC,200\n" + "c" * 40 + ",Album FLAC,300\n")
        config = {"version": 1, "sources": [csv]}
        root = self.root / "inventory"
        def inventory():
            self.profile.write_text(json.dumps(config))
            return gi.run_inventory(self.profile, root / "report.json", root / "state.sqlite3")
        report = inventory()
        source = report["sources"][csv["id"]]
        groups = {c["name"]: c for c in source["category_group_summary"]["groups"]}
        self.assertEqual({k: v["records"] for k, v in groups.items()}, {"Anime": 1, "Movie": 1, "Music": 1})
        self.assertTrue(all(v["catalog_ndjson_bytes"] > 0 and v["catalog_zlib_estimate_bytes"] > 0 for v in groups.values()))
        self.assertTrue(all(v["forum_count"] is None for v in groups.values()))
        csv["enabled"] = False
        report = inventory()
        html = Path(report["html_report"]).read_text()
        self.assertNotIn(csv["id"], html)
        self.assertEqual(report["source_coverage_matrix"]["sources"], [])
        self.assertEqual(report["visible_totals"]["source_observations"], 0)
        self.assertEqual(report["sources"][csv["id"]]["metrics"]["active_records"], 3)
        self.rutor_json[0]["Categories"] = ["Anime"]
        self.write_rutor()
        config["sources"] = [{"id": "rutor", "type": "rutor", "enabled": True,
                              "path": str(self.rutor_path)}]
        report = inventory()
        groups = report["sources"]["rutor"]["category_group_summary"]["groups"]
        self.assertTrue(any(g["name"] == "Anime" and g["records"] > 0 for g in groups))

    def test_html_table_alignment_headers_and_cells(self):
        html = gi._render_html({})
        self.assertIn("th,td{text-align:right;", html)
        self.assertIn("th:first-child,td:first-child{text-align:left}", html)
        self.assertNotIn("th,td{text-align:left;", html)

    def test_directional_coverage_matrix_and_size_estimate(self):
        reports = {name: {"status": "success", "metrics": {"active_records": n, "unique_infohashes": n}}
                   for name, n in (("a", 4), ("b", 2), ("c", 0))}
        reports["disabled-example"] = {"status": "disabled", "metrics": {"active_records": 0}}
        matrix = gi._coverage_matrix(reports, [{"source_a": "a", "source_b": "b", "shared_infohashes": 1}])
        self.assertEqual(matrix["sources"], ["a", "b"])
        rows = {r["source_id"]: r["percent_by_source"] for r in matrix["rows"]}
        self.assertEqual(rows["a"], {"a": 100, "b": 25})
        self.assertEqual(rows["b"], {"a": 50, "b": 100})
        self.assertNotIn("c", rows)
        html = gi._render_html({"sources": reports, "source_intersections": [{"source_a": "a", "source_b": "b", "shared_infohashes": 1}]})
        self.assertIn("25.00%", html)
        self.assertIn("50.00%", html)
        self.assertNotIn("Relative count", html)
        self.assertNotIn("Covered by others (union)", html)
        size = gi._CatalogSize()
        records = [{"ih": "a" * 40, "title": "Тест"}, {"ih": "b" * 40, "size": 0}]
        for record in records:
            size.add(record)
        data = "".join(g._json(r) + "\n" for r in records).encode()
        self.assertEqual(size.result(), {"catalog_ndjson_bytes": len(data),
                         "catalog_zlib_estimate_bytes": len(zlib.compress(data, level=6))})
        self.assertEqual(gi._CatalogSize().result()["catalog_zlib_estimate_bytes"], 0)

    def test_coverage_union_deletions_empty_and_cached_sources(self):
        state = g.State(self.state)
        try:
            # a: 1,2,3; b: 1,2; c: 1 live, 3 deleted; d: 4 deleted.
            # Hash 1 must not count twice; c's deletion must not cover a's 3.
            for source, live, deleted in (("a", "123", ""), ("b", "12", ""),
                                          ("c", "1", "3"), ("d", "", "4")):
                for digit in live + deleted:
                    record = {"ih": digit * 40, "title": "test"} if digit in live else {"del": digit * 40}
                    state.db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                                     (source, digit * 40, 0, g._json(record), "[]", "test", "test", "{}"))
            rows = {r["source_id"]: r for r in gi._source_coverage(state.db, ["a", "empty", "d"])}
            self.assertEqual(rows["a"]["covered_by_other_sources"], 2)
            self.assertEqual(rows["a"]["exclusive_infohashes"], 1)
            self.assertAlmostEqual(rows["a"]["coverage_percent"], 66.6667)
            self.assertEqual(rows["b"]["coverage_percent"], 100)
            self.assertEqual(rows["c"]["coverage_percent"], 100)
            self.assertIsNone(rows["empty"]["coverage_percent"])
            self.assertIsNone(rows["d"]["coverage_percent"])
            html = gi._render_html({"source_coverage": list(rows.values())})
            self.assertIn("Source coverage matrix", html)
            empty = g.State(self.root / "empty.sqlite3")
            try:
                self.assertEqual(gi._source_coverage(empty.db, []), [])
            finally:
                empty.close()
        finally:
            state.close()

    def test_inventory_without_source_processes_all_enabled_only(self):
        self.write_profile(csv_enabled=True, rutor_enabled=True)
        config = json.loads(self.profile.read_text())
        config["sources"].append({"id": "disabled", "type": "rutracker", "enabled": False,
                                  "path": "/nonexistent/disabled.xml"})
        self.profile.write_text(json.dumps(config))
        root = self.root / "inventory"
        report = gi.run_inventory(self.profile, root / "report.json", root / "state.sqlite3")
        self.assertEqual(report["sources_selected"], ["rutor", "torrents-csv-data"])
        self.assertEqual(report["sources"]["disabled"]["status"], "disabled")
        for name in report["sources_selected"]:
            self.assertEqual(report["sources"][name]["status"], "success")
        self.assertIn("source_coverage", json.loads((root / "report.json").read_text()))
        self.assertIn("Source coverage matrix", Path(report["html_report"]).read_text())
        # Explicit selection only refreshes that source; coverage still sees cached rutor.
        repeat = gi.run_inventory(self.profile, root / "report.json", root / "state.sqlite3",
                                  source_ids=["torrents-csv-data"])
        self.assertEqual(repeat["sources"]["rutor"]["status"], "not-selected")
        self.assertEqual(repeat["source_coverage"], report["source_coverage"])

    def test_lean_rutracker_policy_and_raw_inventory(self):
        import xml.etree.ElementTree as ET
        topic = ET.fromstring(self.rutracker_xml).findall("torrent")[1]
        state = g.State(self.state)
        try:
            source = {"category_groups": {"Movie": ["100"]},
                      "extra_fields": {"description": False, "history": False,
                                       "duplicate_hints": False}}
            _, record, categories, provenance = ga._rutracker_topic(
                topic, state, "test", "rutracker", source)
            self.assertEqual(categories, ["Movie"])
            self.assertEqual(record["tags"], ["category:Movie"])
            self.assertFalse({"old", "dup_hints", "content_text"} & provenance.keys())
            state.inventory_mode = True
            self.assertEqual(ga._rutracker_topic(topic, state, "test", "rutracker", source)[2], ["Movies"])
        finally:
            state.close()

    def test_rutracker_description_ids_follow_profile_regex_and_group_policy(self):
        import xml.etree.ElementTree as ET
        topic = ET.fromstring(self.rutracker_xml).findall("torrent")[1]
        topic.find("content").text = (
            '<p>IMDb <a href="https://www.imdb.com/title/tt0133093/">tt0133093</a></p>'
            '<p>Кинопоиск: https://www.kinopoisk.ru/film/301/</p>'
            '<p>Another entry tt7654321</p>'
        )
        default_profile = json.loads(
            (Path(__file__).resolve().parent / "grabber-profile.example.json").read_text(encoding="utf-8")
        )
        default_rutracker = next(item for item in default_profile["sources"] if item.get("id") == "rutracker")
        source = {
            "category_groups": {"Movie": ["100"], "Music": ["200"]},
            "description_identifier_groups": ["Movie"],
            "description_identifier_regexes": default_rutracker["description_identifier_regexes"],
            "extra_fields": {"description": False},
        }
        state = g.State(self.root / "description-tags.sqlite3")
        try:
            _, movie_record, _, movie_provenance = ga._rutracker_topic(topic, state, "test", "rutracker", source)
            self.assertIn("id:imdb:tt0133093", movie_record["tags"])
            self.assertIn("id:imdb:tt7654321", movie_record["tags"])
            self.assertIn("id:kinopoisk:301", movie_record["tags"])
            self.assertNotIn("content_text", movie_provenance)
            source["description_identifier_groups"] = ["Music"]
            _, music_record, _, _ = ga._rutracker_topic(topic, state, "test", "rutracker", source)
            self.assertNotIn("id:imdb:tt0133093", music_record["tags"])
        finally:
            state.close()

    def test_rutracker_inventory_accepts_long_forum_labels_and_keeps_provider_ids(self):
        long_label = (
            "Кино, Видео и ТВ - Зарубежное кино - "
            "Классика мирового кинематографа"
        )
        self.assertGreater(len(("category:" + long_label).encode("utf-8")), 128)
        xml = self.rutracker_xml.replace(
            b'<forum id="100">Movies</forum>',
            f'<forum id="100">{long_label}</forum>'.encode("utf-8"),
        )
        xml = xml.replace(
            b"<content>&lt;p&gt;Sanitized &lt;b&gt;description&lt;/b&gt;"
            b"&lt;script&gt;bad()&lt;/script&gt;&lt;/p&gt;</content>",
            b"<content>&lt;p&gt;IMDb tt0133093; Kinopoisk: 301&lt;/p&gt;</content>",
        )
        source_path = self.root / "rutracker-long-category.xml.xz"
        source_path.write_bytes(lzma.compress(xml))

        default_profile = json.loads(
            (Path(__file__).resolve().parent / "grabber-profile.example.json")
            .read_text(encoding="utf-8")
        )
        source = dict(next(
            item for item in default_profile["sources"] if item.get("id") == "rutracker"
        ))
        source.update({
            "path": str(source_path),
            "forum_include_ids": ["100"],
            "category_groups": {"Movie": ["100"]},
            "description_identifier_groups": ["Movie"],
            "extra_fields": {
                "description": False, "history": False, "duplicate_hints": False,
            },
        })
        self.profile.write_text(
            json.dumps({"version": 1, "sources": [source]}), encoding="utf-8"
        )
        root = self.root / "rutracker-long-category-inventory"
        report = gi.run_inventory(
            self.profile, root / "report.json", root / "inventory.sqlite3"
        )

        result = report["sources"]["rutracker"]
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(result.get("rejected", 0), 0)
        self.assertEqual(result["metrics"]["active_records"], 1)
        self.assertEqual(result["metrics"]["deleted_topics"], 1)
        categories = {item["name"]: item for item in result["categories"]}
        self.assertEqual(categories[long_label]["records"], 1)
        self.assertEqual(categories[long_label]["deleted_topics"], 1)
        self.assertEqual(result["identifier_counts"]["by_provider"]["imdb"], {
            "distinct": 1, "records": 1,
        })
        self.assertEqual(result["identifier_counts"]["by_provider"]["kinopoisk"], {
            "distinct": 1, "records": 1,
        })

        state = g.State(root / "inventory.sqlite3")
        try:
            row = state.db.execute(
                "SELECT record_json FROM observations WHERE source_id=? AND ih=?",
                ("rutracker", "d" * 40),
            ).fetchone()
            record = json.loads(row["record_json"])
            self.assertIn("category:Movie", record["tags"])
            self.assertIn("id:imdb:tt0133093", record["tags"])
            self.assertIn("id:kinopoisk:301", record["tags"])
            self.assertFalse(any(tag.endswith(long_label) for tag in record["tags"]))
        finally:
            state.close()

    def test_rutracker_description_sample_scanner_preserves_markup_and_filters_forums(self):
        output = self.root / "work" / "rutracker-samples.jsonl"
        count = rutracker_samples.scan(self.rutracker_path, output, {"100"})
        self.assertEqual(count, 1)
        rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        sample = rows[0]
        self.assertEqual(sample["topic_id"], "new-topic")
        self.assertEqual(sample["forum_id"], "100")
        self.assertEqual(sample["infohash"], "d" * 40)
        # Keep the original escaped markup/script tag visible for regex analysis.
        self.assertIn("&lt;p&gt;Sanitized", sample["description"])
        self.assertIn("&lt;b&gt;description&lt;/b&gt;", sample["description"])
        self.assertIn("&lt;script&gt;bad()&lt;/script&gt;", sample["description"])

        excluded = self.root / "work" / "rutracker-excluded.jsonl"
        self.assertEqual(rutracker_samples.scan(self.rutracker_path, excluded, {"200"}), 0)
        self.assertTrue(excluded.exists())
        self.assertEqual(excluded.read_text(encoding="utf-8"), "")

        profile = json.loads(
            (Path(__file__).resolve().parent / "grabber-profile.example.json").read_text(encoding="utf-8")
        )
        rutracker = next(item for item in profile["sources"] if item.get("id") == "rutracker")
        forums = rutracker_samples.movie_forum_ids(rutracker)
        self.assertIn("100", forums)
        self.assertIn("9", forums)
        self.assertNotIn("466", forums)  # MusicLossless is deliberately excluded.

    def test_inventory_deleted_sidecar_and_policy_refresh(self):
        source = {"id": "rutracker", "type": "rutracker", "enabled": True,
                  "path": str(self.rutracker_path)}
        config = {"version": 1, "sources": [source]}
        self.profile.write_text(json.dumps(config))
        root = self.root / "inventory"
        def inventory():
            return gi.run_inventory(self.profile, root / "report.json", root / "state.sqlite3")
        first = inventory()["sources"]["rutracker"]
        deleted = self.read_rows(Path(first["deleted_file"]))
        self.assertEqual([row["ih"] for row in deleted], ["a" * 40])
        self.assertEqual(first["metrics"]["active_records"], 1)
        self.assertEqual(inventory()["sources"]["rutracker"]["status"], "unchanged")
        source["extra_fields"] = {"description": False}
        self.profile.write_text(json.dumps(config))
        self.assertEqual(inventory()["sources"]["rutracker"]["status"], "success")
        db = g.State(root / "state.sqlite3")
        try:
            for row in db.db.execute("SELECT provenance_json FROM observations"):
                self.assertNotIn("content_text", json.loads(row[0]))
        finally:
            db.close()

    def test_remote_csv_inventory_and_truncated_download(self):
        from unittest.mock import patch

        payload = self.csv_path.read_bytes()

        class Response(io.BytesIO):
            status = 200
            chunked = False

            def __init__(self, length):
                super().__init__(payload)
                self.headers = {"Content-Length": str(length)}

            def geturl(self):
                return "https://example.test/torrents.csv"

        source = {"id": "csv", "type": "csv", "url": "https://example.test/torrents.csv",
                  "remote_enabled": True, "enabled": True}
        self.profile.write_text(json.dumps({"version": 1, "sources": [source]}))

        def inventory():
            return gi.run_inventory(self.profile, self.report, self.state)["sources"]["csv"]

        with patch.object(g.urllib.request, "urlopen", side_effect=[
                Response(len(payload)), Response(len(payload)), Response(len(payload) + 1)]):
            first = inventory()
            self.assertEqual(first["status"], "success")
            self.assertGreater(first["accepted"], 0)
            self.assertEqual(first["checkpoint_after"]["file_sha256"], g._sha256(payload))
            self.assertEqual(inventory()["status"], "unchanged")
            failed = inventory()
            self.assertEqual(failed["status"], "failed")
            self.assertIn("incomplete", failed["reason"])
            self.assertEqual(failed["metrics"]["active_records"], first["metrics"]["active_records"])

    def test_local_dir_caches_remote_rutor_and_csv_downloads(self):
        from argparse import Namespace
        from unittest.mock import patch

        cache = self.root / "source-cache"
        config = {
            "version": 1,
            "sources": [
                {"id": "rutor", "type": "rutor", "enabled": True, "priority": 20,
                 "url": "https://example.test/rutor.ls", "remote_enabled": True},
                {"id": "torrents-csv-data", "type": "csv", "enabled": True, "priority": 10,
                 "url": "https://example.test/torrents.csv", "remote_enabled": True},
            ],
        }
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        args = Namespace(local_dir=cache, keep=None, drop=None, include_unique_ids=True,
                         include_rutracker_description_ids=True)

        def materialize():
            return publish_wrapper.build_work_profile(
                None, self.root / "cache-work", self.profile, args
            )

        effective, cfg, _, _ = materialize()
        by_id = {source["id"]: source for source in cfg["sources"]}
        self.assertEqual(by_id["rutor"]["download_path"], str(cache / "rutor.ls"))
        self.assertEqual(by_id["torrents-csv-data"]["download_path"], str(cache / "torrents.csv"))
        self.assertNotIn("path", by_id["rutor"])
        self.assertNotIn("path", by_id["torrents-csv-data"])

        rutor_payload = self.rutor_path.read_bytes()
        csv_payload = self.csv_path.read_bytes()

        class Response(io.BytesIO):
            status = 200
            chunked = False

            def __init__(self, payload, url):
                super().__init__(payload)
                self.headers = {"Content-Length": str(len(payload))}
                self.url = url

            def geturl(self):
                return self.url

        def open_source(request, timeout=0):
            url = getattr(request, "full_url", str(request))
            if url.endswith("/rutor.ls"):
                return Response(rutor_payload, url)
            if url.endswith("/torrents.csv"):
                return Response(csv_payload, url)
            raise AssertionError("unexpected URL: " + url)

        with patch.object(g.urllib.request, "urlopen", side_effect=open_source):
            first = g.run_grabber(effective, self.full, self.delta, self.report, self.state, self.dump)

        self.assertEqual(first["sources"]["rutor"]["status"], "success")
        self.assertEqual(first["sources"]["torrents-csv-data"]["status"], "success")
        self.assertEqual((cache / "rutor.ls").read_bytes(), rutor_payload)
        self.assertEqual((cache / "torrents.csv").read_bytes(), csv_payload)
        self.assertEqual(list(cache.glob("*.part")), [])
        self.assertEqual(list(cache.glob(".*.part")), [])

        # A completed grabber run remains pending until publisher acknowledgement.
        # Acknowledge this fixture run so its checkpoints are committed before
        # verifying that the cached snapshots make the next run unchanged.
        acknowledged = g.ack_run(
            self.state, first["run_id"], self.full, first["counts"]["delta"], mode="delta"
        )
        self.assertEqual(acknowledged["status"], "acknowledged")

        effective, cfg, _, _ = materialize()
        by_id = {source["id"]: source for source in cfg["sources"]}
        self.assertEqual(by_id["rutor"]["path"], str(cache / "rutor.ls"))
        self.assertEqual(by_id["torrents-csv-data"]["path"], str(cache / "torrents.csv"))
        self.assertNotIn("download_path", by_id["rutor"])
        self.assertNotIn("download_path", by_id["torrents-csv-data"])

        with patch.object(g.urllib.request, "urlopen",
                          side_effect=AssertionError("cached inputs must not be downloaded")):
            second = g.run_grabber(effective, self.full, self.delta, self.report, self.state, self.dump)
        self.assertEqual(second["sources"]["rutor"]["status"], "unchanged")
        self.assertEqual(second["sources"]["torrents-csv-data"]["status"], "unchanged")

    def test_csv_first_group_and_policy_refresh(self):
        self.csv_path.write_text("infohash,name\n" + "e" * 40 + ",Film x264 AAC\n" +
                                 "f" * 40 + ",Album AAC\n")
        source = {"id": "csv", "type": "csv", "enabled": True,
                  "path": str(self.csv_path),
                  "inventory_categories": {"Video": ["x264"], "Music": ["AAC"]}}
        config = {"version": 1, "sources": [source]}
        root = self.root / "inventory"
        def inventory():
            self.profile.write_text(json.dumps(config))
            return gi.run_inventory(self.profile, root / "report.json", root / "state.sqlite3")
        self.assertEqual(inventory()["sources"]["csv"]["metrics"]["records_matching_multiple_categories"], 1)
        source["inventory_category_mode"] = "first"
        report = inventory()["sources"]["csv"]
        self.assertEqual(report["status"], "success")
        self.assertEqual(report["metrics"]["records_matching_multiple_categories"], 0)
        self.assertEqual({c["name"]: c["records"] for c in report["categories"]}, {"Video": 1, "Music": 1})

    def test_inventory_shard_extras_compare_real_serialized_rows(self):
        record = {"ih": "a" * 40, "title": "Video", "size": 42}
        extras = {"Year": 2025}
        entries = {}
        gi._add_shard(entries, {"Movie": "movies", "Series": "series"},
                      ["Movie", "Series"], record, extras)
        [row] = gi._shard_summary(entries)
        self.assertEqual((row["name"], row["categories"], row["records"], row["torrent_size_bytes"]),
                         ("movies", ["Movie"], 1, 42))
        self.assertEqual(row["extra_field_counts"], {"Year": 1})
        for actual, expected in [(row, record), (row["with_local_provenance"], {**record, "provenance": extras})]:
            data = (g._json(expected) + "\n").encode()
            self.assertEqual(actual["catalog_ndjson_bytes"], len(data))
            self.assertEqual(actual["catalog_zlib_estimate_bytes"], len(zlib.compress(data, 6)))
        html = gi._render_html({"sources": {"csv": {"status": "failed", "reason": "CSV Git HEAD lookup failed",
            "category_group_summary": {"shards": [row]}}}})
        for text in ("CSV Git HEAD lookup failed", "Planned shards", "Year: 1", "With extras: zlib"):
            self.assertIn(text, html)

    def test_inventory_example_uses_conservative_csv_labels(self):
        profile = Path(__file__).resolve().parent / "profiles/catalog-inventory.example.json"
        csv_source, rutor, rutracker = g._load_config(profile)["sources"][:3]
        default_csv = g._load_config(profile.parents[1] / "grabber-profile.example.json")["sources"][0]
        for source in (csv_source, default_csv):
            groups = g._compile_inventory_title_groups(source)
            self.assertEqual(list(groups), ["Anime", "MovieUHD", "Movie", "Music"])
            self.assertEqual(source["inventory_shard_map"]["Music"], "music")
            for title, expected in {"[SubsPlease] Show 2160p.mkv": "Anime",
                                    "Film 2160p.mkv": "MovieUHD", "Film x264 AAC": "Movie",
                                    "Album.FLAC": "Music", "Album.mp3": "Music", "Track.mp2": "Music",
                                    "Album.flac + album.mp3": "Music", "Album.m4a": "Music",
                                    "Album 4K.flac": "Music"}.items():
                self.assertEqual(next((name for name, patterns in groups.items()
                                       if any(pattern.search(title) for pattern in patterns)), None), expected)
        mapping = rutor["inventory_shard_map"]
        self.assertEqual(mapping["CartoonMovie"], mapping["CartoonSeries"])
        self.assertEqual(mapping["DocMovie"], mapping["DocSeries"])
        self.assertEqual(set(rutracker["forum_include_ids"]),
                         {i for ids in rutracker["category_groups"].values() for i in ids})

    def test_source_policy_validation_and_curated_profile(self):
        from grabber_policy import validate_source_policy, policy_revision
        self.assertNotEqual(
            policy_revision({"inventory_categories": {"Video": ["x"], "Music": ["y"]}}),
            policy_revision({"inventory_categories": {"Music": ["y"], "Video": ["x"]}}))
        for source in ({"extra_fields": {"description": "false"}},
                       {"category_groups": {"Movie": [100], "Music": ["100"]}},
                       {"inventory_category_mode": "random"}):
            with self.assertRaises(ValueError):
                validate_source_policy(source)
        path = Path(__file__).resolve().parent / "profiles/rutracker-media.example.json"
        config = g._load_config(path)
        source = config["sources"][0]
        self.assertFalse(source["enabled"])
        self.assertIn("Music", source["category_groups"])
        self.assertIn("Anime", source["category_groups"])
        self.assertIn("1105", source["category_groups"]["Anime"])
        self.assertEqual(set(source["forum_include_ids"]),
                         {i for ids in source["category_groups"].values() for i in ids})

    def test_inventory_cross_source_lookups_use_hash_index(self):
        state = g.State(self.root / "inventory-hash-index.sqlite3")
        try:
            sources = {
                "alpha": set(f"shared-{i:05d}" for i in range(2500)) |
                         set(f"alpha-only-{i:05d}" for i in range(500)),
                "beta": set(f"shared-{i:05d}" for i in range(2000)) |
                        set(f"beta-only-{i:05d}" for i in range(1000)),
                "gamma": set(f"shared-{i:05d}" for i in range(1000, 2500)) |
                         set(f"gamma-only-{i:05d}" for i in range(500)),
            }
            for source_id, hashes in sources.items():
                state.db.executemany(
                    "INSERT INTO observations(source_id,ih,priority,record_json,categories_json,source_ref,revision,provenance_json) "
                    "VALUES(?,?,0,?,?,?,?,'{}')",
                    ((source_id, ih, g._json({"ih": ih, "title": ih, "shard": "default"}),
                      "[]", ih, "fixture") for ih in hashes),
                )
            state.db.execute(
                "INSERT INTO observations(source_id,ih,priority,record_json,categories_json,source_ref,revision,provenance_json) "
                "VALUES('alpha','deleted-hash',0,'{\"del\":\"deleted-hash\"}','[]','deleted','fixture','{}')"
            )
            gi._build_publishable_hashes(state)
            intersections = {
                (row["source_a"], row["source_b"]): row["shared_infohashes"]
                for row in gi._intersections(state.db)
            }
            self.assertEqual(intersections, {
                ("alpha", "beta"): 2000,
                ("alpha", "gamma"): 1500,
                ("beta", "gamma"): 1000,
            })
            coverage = {
                row["source_id"]: (row["active_infohashes"], row["covered_by_other_sources"],
                                   row["exclusive_infohashes"])
                for row in gi._source_coverage(state.db, list(sources))
            }
            self.assertEqual(coverage, {
                "alpha": (3000, 2500, 500),
                "beta": (3000, 2000, 1000),
                "gamma": (2000, 1500, 500),
            })
            join_plan = [row["detail"] for row in state.db.execute(
                "EXPLAIN QUERY PLAN SELECT a.source_id,b.source_id FROM inventory_publishable_hashes a "
                "JOIN inventory_publishable_hashes b ON a.ih=b.ih AND a.source_id < b.source_id"
            )]
            coverage_plan = [row["detail"] for row in state.db.execute(
                "EXPLAIN QUERY PLAN SELECT a.source_id FROM inventory_publishable_hashes a "
                "WHERE EXISTS (SELECT 1 FROM inventory_publishable_hashes b "
                "WHERE b.ih=a.ih AND b.source_id!=a.source_id)"
            )]
            self.assertTrue(any("inventory_publishable_hashes_by_hash" in detail for detail in join_plan))
            self.assertTrue(any("inventory_publishable_hashes_by_hash" in detail for detail in coverage_plan))
        finally:
            state.close()

    def test_inventory_runs_sources_separately_and_reports_categories_and_overlap(self):
        config = json.loads(self.profile.read_text(encoding="utf-8"))
        csv_source = next(item for item in config["sources"] if item["id"] == "torrents-csv-data")
        csv_source["inventory_categories"] = {
            "Video": [r"(?i)\.(?:mkv|mp4)$"],
            "Audio": [r"(?i)\b(?:FLAC|MP3)\b"],
        }
        csv_source["filters"]["title_regex"]["include"].append(r"(?i)\b(?:FLAC|MP3)\b")
        with self.csv_path.open("a", encoding="utf-8") as csv_stream:
            csv_stream.write("eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee,\"Live album FLAC\",300000000,1700000300,1,0,0,0,0\n")
        config["sources"].append({
            "id": "rutracker", "type": "rutracker", "enabled": True,
            "priority": 30, "path": str(self.rutracker_path),
            "forum_include_ids": [], "max_topics": 10,
        })
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        inventory_root = self.root / "inventory"
        report_path = inventory_root / "inventory-report.json"
        state_path = inventory_root / "inventory.sqlite3"
        categories_dir = inventory_root / "categories"

        report = gi.run_inventory(
            self.profile, report_path, state_path, categories_dir,
        )
        self.assertEqual(report["status"], "complete")
        self.assertFalse((inventory_root / "catalog-full.ndjson").exists())
        self.assertFalse((inventory_root / "catalog-delta.ndjson").exists())

        csv = report["sources"]["torrents-csv-data"]
        rutor = report["sources"]["rutor"]
        rutracker = report["sources"]["rutracker"]
        self.assertEqual(csv["status"], "success")
        self.assertEqual(csv["metrics"]["active_records"], 2)
        self.assertEqual(csv["metrics"]["category_count"], 2)
        self.assertIn("heuristic", csv["category_model"].lower())
        csv_categories = {item["name"]: item for item in csv["categories"]}
        self.assertEqual(csv_categories["Video"]["records"], 1)
        self.assertEqual(csv_categories["Audio"]["records"], 1)
        self.assertTrue(report["html_report"].endswith("inventory-report.html"))
        html_report = Path(report["html_report"]).read_text(encoding="utf-8")
        self.assertIn("Source overview", html_report)
        self.assertIn("<details><summary>Field mapping and extra fields</summary>", html_report)
        self.assertIn({"input": "created_unix", "output": "date", "destination": "record"},
                      csv["field_summary"])
        self.assertTrue(any(row["output"] == "ih" and row["input"] == "Hash / Magnet xt"
                            for row in rutor["field_summary"]))
        disabled = gi._field_summary({"extra_fields": {"description": False}}, "rutracker")
        self.assertIn({"input": "content", "output": "—",
                       "destination": "dropped (extra_fields.description=false)"}, disabled)
        self.assertIn({"input": "dup", "output": "dup_hints", "destination": "local provenance"},
                      disabled)
        self.assertIn("Video", html_report)
        self.assertIn("Audio", html_report)
        self.assertEqual(rutor["status"], "success")
        self.assertEqual(rutor["metrics"]["active_records"], 2)
        self.assertEqual(rutor["metrics"]["category_count"], 1)
        movies = next(x for x in rutor["categories"] if x["name"] == "Movies")
        self.assertEqual(movies["records"], 2)
        self.assertGreater(movies["torrent_size_bytes"], 0)
        self.assertEqual(rutracker["status"], "success")
        self.assertEqual(rutracker["metrics"]["active_records"], 1)
        self.assertEqual(rutracker["metrics"]["deleted_topics"], 1)
        self.assertEqual(rutracker["metrics"]["category_count"], 1)
        self.assertEqual(next(x for x in rutracker["categories"] if x["name"] == "Movies")["records"], 1)

        shared = {
            (x["source_a"], x["source_b"]): x["shared_infohashes"]
            for x in report["source_intersections"]
        }
        self.assertEqual(shared[("rutor", "torrents-csv-data")], 1)
        self.assertTrue((categories_dir / "rutracker.json").is_file())

        # A second pass against unchanged snapshot sources reuses their independent inventory.
        repeated = gi.run_inventory(
            self.profile, report_path, state_path, categories_dir,
            source_ids=["rutracker"],
        )
        self.assertEqual(repeated["sources"]["rutracker"]["status"], "unchanged")
        self.assertEqual(repeated["sources"]["rutor"]["status"], "not-selected")
        self.assertEqual(repeated["sources"]["rutor"]["metrics"]["active_records"], 2)

        # A partially parsed snapshot keeps the prior inventory and defers its checkpoint.
        original_rutor_rows = list(self.rutor_json)
        self.rutor_json = original_rutor_rows + [{
            "Hash": "not-an-infohash",
            "Title": "Bad row",
            "CreateDate": "2024-01-03T00:00:00Z",
            "Size": "1 MB",
            "Categories": ["Broken"],
        }]
        self.write_rutor()
        partial = gi.run_inventory(
            self.profile, report_path, state_path, categories_dir,
            source_ids=["rutor"],
        )
        partial_rutor = partial["sources"]["rutor"]
        self.assertEqual(partial_rutor["status"], "degraded")
        self.assertFalse(partial_rutor["snapshot_replaced"])
        self.assertTrue(partial_rutor["checkpoint_deferred"])
        self.assertIsNone(partial_rutor["checkpoint_after"])
        self.assertEqual(partial_rutor["metrics"]["active_records"], 2)

        self.rutor_json = original_rutor_rows
        self.write_rutor()

        # A failed refresh must not erase the last successful source inventory.
        broken = json.loads(self.profile.read_text(encoding="utf-8"))
        for source in broken["sources"]:
            if source["id"] == "rutor":
                source["path"] = str(self.root / "missing-rutor.ls")
        self.profile.write_text(json.dumps(broken), encoding="utf-8")
        failed = gi.run_inventory(
            self.profile, report_path, state_path, categories_dir,
            source_ids=["rutor"],
        )
        self.assertEqual(failed["sources"]["rutor"]["status"], "failed")
        self.assertTrue(failed["sources"]["rutor"]["stale_cache_used"])
        self.assertEqual(failed["sources"]["rutor"]["metrics"]["active_records"], 2)

    def test_csv_rutor_merge_and_category_dump(self):
        report = self.run_once()
        rows = self.read_rows(self.full)
        by_hash = {row["ih"]: row for row in rows}
        self.assertEqual(report["status"], "complete")
        self.assertEqual(len(rows), 2)
        self.assertNotIn("b" * 40, by_hash)  # title regex filter
        self.assertEqual(by_hash["a" * 40]["title"], "Higher priority title")
        self.assertEqual(by_hash["a" * 40]["shard"], "films")
        self.assertEqual(by_hash["a" * 40]["size"], 2 * 1024 * 1024)
        self.assertEqual(by_hash["c" * 40]["size"], int(1.5 * 1024 ** 3))
        self.assertEqual(by_hash["c" * 40]["date"], 1704157445)
        self.assertEqual(len(by_hash["c" * 40]["trackers"]), 2)
        self.assertEqual(by_hash["c" * 40]["tags"], ["category:movie"])
        self.assertEqual(self.read_rows(self.delta), rows)
        self.assertEqual((self.dump / "rutor.txt").read_text(encoding="utf-8"), "Movies\n")
        self.assertTrue((self.root / "work" / "pending-run.json").is_file())

    def test_example_csv_title_filter_includes_audio_and_excludes_iso(self):
        profile_path = Path(__file__).resolve().parent / "grabber-profile.example.json"
        config = json.loads(profile_path.read_text(encoding="utf-8"))
        source = next(item for item in config["sources"] if item["id"] == "torrents-csv-data")
        compiled = g._compile_title_filter(source)
        self.assertTrue(g._title_allowed("Artist - Album FLAC", compiled))
        self.assertTrue(g._title_allowed("Artist - Album DSD256", compiled))
        self.assertTrue(g._title_allowed("Artist - Album SACD-R", compiled))
        self.assertTrue(g._title_allowed("Movie.release.mkv", compiled))
        self.assertFalse(g._title_allowed("Disc image.iso", compiled))

    def test_ack_delta_then_unchanged_run_is_idempotent(self):
        first = self.run_once()
        ack = g.ack_run(self.state, first["run_id"], self.full, 2, "auto")
        self.assertEqual(ack["mode"], "delta")
        second = self.run_once()
        self.assertEqual(second["counts"], {"full": 2, "delta": 0})
        self.assertEqual(second["sources"]["torrents-csv-data"]["status"], "unchanged")
        self.assertEqual(second["sources"]["rutor"]["status"], "unchanged")
        ack2 = g.ack_run(self.state, second["run_id"], self.full, 0, "auto")
        self.assertEqual(ack2["accepted_count"], 0)

    def test_changed_worktree_csv_produces_delta_and_checkpoint_waits_for_ack(self):
        self.write_profile(rutor_enabled=False)
        first = self.run_once()
        g.ack_run(self.state, first["run_id"], self.full, 1, "auto")
        old_checkpoint = g.State(self.state).checkpoint("torrents-csv-data")
        csv = self.csv_path.read_text(encoding="utf-8").replace("CSV title only.mkv", "Updated CSV title.mkv")
        self.csv_path.write_text(csv, encoding="utf-8")  # dirty worktree; no commit required
        second = self.run_once()
        self.assertEqual(second["counts"]["delta"], 1)
        delta = self.read_rows(self.delta)
        self.assertEqual(delta[0]["title"], "Updated CSV title.mkv")
        current_before_ack = g.State(self.state).checkpoint("torrents-csv-data")
        self.assertEqual(current_before_ack, old_checkpoint)
        g.ack_run(self.state, second["run_id"], self.full, 1, "delta")
        current_after_ack = g.State(self.state).checkpoint("torrents-csv-data")
        self.assertNotEqual(current_after_ack, old_checkpoint)

    def test_failed_source_isolated_and_last_known_good_reused(self):
        first = self.run_once()
        g.ack_run(self.state, first["run_id"], self.full, 2, "auto")
        old_checkpoint = g.State(self.state).checkpoint("rutor")
        self.rutor_path.write_bytes(b"not raw deflate")
        report = self.run_once()
        self.assertEqual(report["status"], "degraded")
        self.assertEqual(report["sources"]["rutor"]["status"], "failed")
        self.assertEqual(report["counts"]["full"], 2)
        self.assertEqual(g.State(self.state).checkpoint("rutor"), old_checkpoint)
        g.ack_run(self.state, report["run_id"], self.full, 0, "delta")
        self.assertEqual(g.State(self.state).checkpoint("rutor"), old_checkpoint)

    def test_manual_full_replace_persists_omission_and_override(self):
        first = self.run_once()
        g.ack_run(self.state, first["run_id"], self.full, 2, "auto")
        second = self.run_once()
        rows = self.read_rows(self.full)
        edited = [row for row in rows if row["ih"] == "a" * 40]
        edited[0]["title"] = "Operator reviewed title"
        self.full.write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n" for row in edited), encoding="utf-8")
        ack = g.ack_run(self.state, second["run_id"], self.full, 1, "auto")
        self.assertEqual(ack["mode"], "replace")
        third = self.run_once()
        current = self.read_rows(self.full)
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0]["title"], "Operator reviewed title")
        self.assertEqual(third["counts"]["delta"], 0)
        g.ack_run(self.state, third["run_id"], self.full, 0, "auto")

    def test_ack_count_mismatch_does_not_advance_checkpoint(self):
        report = self.run_once()
        with self.assertRaises(g.GrabberError):
            g.ack_run(self.state, report["run_id"], self.full, 99, "auto")
        state = g.State(self.state)
        self.assertIsNone(state.checkpoint("torrents-csv-data"))
        state.close()

    def test_tampered_delta_is_rejected_before_checkpoint_ack(self):
        report = self.run_once()
        original = self.delta.read_bytes()
        self.delta.write_bytes(original + b"\n")
        with self.assertRaisesRegex(g.GrabberError, "delta file was edited independently"):
            g.ack_run(self.state, report["run_id"], self.full, 2, "auto")
        state = g.State(self.state)
        try:
            self.assertIsNone(state.checkpoint("torrents-csv-data"))
        finally:
            state.close()
        self.delta.write_bytes(original)
        g.ack_run(self.state, report["run_id"], self.full, 2, "auto")

    def test_manual_clear_is_blocked_while_review_is_pending(self):
        report = self.run_once()
        with self.assertRaisesRegex(g.GrabberError, "resolve pending run"):
            g.manual_state(self.state, "clear", "both", "a" * 40)
        g.discard_run(self.state, report["run_id"])

    def test_all_sources_disabled_is_noop_without_pending_run(self):
        self.write_profile(csv_enabled=False, rutor_enabled=False)
        report = self.run_once()
        self.assertEqual(report["status"], "no-op")
        self.assertFalse((self.root / "work" / "pending-run.json").exists())

    def test_same_source_conflicting_duplicate_hash_is_quarantined(self):
        self.write_profile(rutor_enabled=False)
        with self.csv_path.open("a", encoding="utf-8") as stream:
            stream.write("a" * 40 + ',"Conflicting duplicate.mkv",1000,1700000000,0,0,0,0,0\n')
        report = self.run_once()
        rows = self.read_rows(self.full)
        self.assertNotIn("a" * 40, {row["ih"] for row in rows})
        self.assertGreater(report["sources"]["torrents-csv-data"]["conflicts"], 0)


    def test_volatile_csv_metrics_update_local_provenance_not_catalog_delta(self):
        self.write_profile(rutor_enabled=False)
        first = self.run_once()
        g.ack_run(self.state, first["run_id"], self.full, 1, "auto")
        original = self.csv_path.read_text(encoding="utf-8")
        self.csv_path.write_text(original.replace(",1000,1700000000,2,1,3,", ",1000,1700000000,99,7,123,"), encoding="utf-8")
        second = self.run_once()
        self.assertEqual(second["counts"]["delta"], 0)
        g.ack_run(self.state, second["run_id"], self.full, 0, "auto")
        state = g.State(self.state)
        try:
            row = state.db.execute("SELECT provenance_json FROM observations WHERE source_id=? AND ih=?",
                                   ("torrents-csv-data", "a" * 40)).fetchone()
            provenance = json.loads(row[0])
            self.assertEqual(provenance["seeders"], 99)
            self.assertEqual(provenance["leechers"], 7)
            self.assertEqual(provenance["completed"], 123)
        finally:
            state.close()

    def test_csv_partial_parse_is_rolled_back_when_source_fails(self):
        # The first CSV row is valid, but decoding fails later. The source savepoint
        # must discard the partial batch while the healthy Rutor adapter continues.
        self.rutor_json = [self.rutor_json[0]]
        self.write_rutor()
        original = self.csv_path.read_bytes()
        self.csv_path.write_bytes(original + b"\xff\xfe\xfa")
        report = self.run_once()
        self.assertEqual(report["sources"]["torrents-csv-data"]["status"], "failed")
        self.assertEqual(report["sources"]["rutor"]["status"], "success")
        rows = self.read_rows(self.full)
        self.assertNotIn("a" * 40, {row["ih"] for row in rows})
        self.assertIn("c" * 40, {row["ih"] for row in rows})

    def test_priority_and_category_mapping_changes_apply_to_cached_observations(self):
        first = self.run_once()
        g.ack_run(self.state, first["run_id"], self.full, 2, "auto")
        config = json.loads(self.profile.read_text(encoding="utf-8"))
        config["publisher"]["category_map"]["Movies"] = "films"
        config["publisher"]["shard_policy"]["category_map"] = {"films": "movie-shard"}
        for source in config["sources"]:
            if source["id"] == "rutor":
                source["priority"] = 5
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        second = self.run_once()
        rows = {row["ih"]: row for row in self.read_rows(self.full)}
        # Existing published shard stays stable, while category tags are re-mapped.
        self.assertEqual(rows["c" * 40]["tags"], ["category:films"])
        self.assertEqual(rows["c" * 40]["shard"], "films")
        g.ack_run(self.state, second["run_id"], self.full, second["counts"]["delta"], "delta")
        state = g.State(self.state)
        try:
            priority = state.db.execute("SELECT priority FROM observations WHERE source_id='rutor' AND ih=?", ("c" * 40,)).fetchone()[0]
            self.assertEqual(priority, 5)
        finally:
            state.close()

    def test_manual_replace_suppresses_newly_discovered_unstaged_rows(self):
        self.write_profile(rutor_enabled=False)
        first = self.run_once()
        g.ack_run(self.state, first["run_id"], self.full, 1, "auto")
        with self.csv_path.open("a", encoding="utf-8") as stream:
            stream.write("d" * 40 + ',"New item.mkv",3000,1700000200,0,0,0,0,0\n')
        second = self.run_once()
        self.assertEqual(second["counts"]["full"], 2)
        # The new row has never been published. Omitting it from the edited full
        # file must still persist a suppression before the source checkpoint advances.
        only_old = self.read_rows(self.full)[0]
        self.full.write_text(json.dumps(only_old, separators=(",", ":")) + "\n", encoding="utf-8")
        ack = g.ack_run(self.state, second["run_id"], self.full, 1, "auto")
        self.assertEqual(ack["mode"], "replace")
        third = self.run_once()
        self.assertEqual(third["counts"]["full"], 1)
        self.assertNotIn("d" * 40, {row["ih"] for row in self.read_rows(self.full)})
        g.ack_run(self.state, third["run_id"], self.full, 0, "auto")


    def test_safe_tracker_filter_drops_private_announce_credentials(self):
        self.assertEqual(g._safe_tracker_url("udp://tracker.example:80/announce"),
                         "udp://tracker.example:80/announce")
        self.assertIsNone(g._safe_tracker_url("https://tracker.example/announce?passkey=secret"))
        self.assertIsNone(g._safe_tracker_url("https://tracker.example/privatepasskey1234567890123456/announce"))
        self.assertIsNone(g._safe_tracker_url("https://user:secret@tracker.example/announce"))
        self.assertIsNone(g._safe_tracker_url("udp://tracker.example:99999/announce"))

    def test_manual_list_and_clear_operations(self):
        report = self.run_once()
        g.ack_run(self.state, report["run_id"], self.full, 2, "auto")
        next_run = self.run_once()
        edited = self.read_rows(self.full)
        edited[0]["title"] = "Manual override"
        self.full.write_text("".join(json.dumps(row, separators=(",", ":")) + "\n" for row in edited[:1]), encoding="utf-8")
        g.ack_run(self.state, next_run["run_id"], self.full, 1, "auto")
        listed = g.manual_state(self.state, "list")
        self.assertIn("a" * 40, {row["ih"] for row in listed["overrides"]})
        self.assertIn("c" * 40, {row["ih"] for row in listed["suppressions"]})
        cleared = g.manual_state(self.state, "clear", "both", "a" * 40)
        self.assertEqual(cleared["removed"]["overrides"], 1)
        g.manual_state(self.state, "clear", "suppression", "c" * 40)
        rerun = self.run_once()
        values = {row["ih"]: row for row in self.read_rows(self.full)}
        self.assertEqual(len(values), 2)
        self.assertEqual(values["a" * 40]["title"], "Higher priority title")
        self.assertIn("c" * 40, values)
        g.discard_run(self.state, rerun["run_id"])

    def test_binary_and_decimal_size_rounding(self):
        self.assertEqual(g._parse_size("1.5 MB", "binary"), 1572864)
        self.assertEqual(g._parse_size("1.5 MB", "decimal"), 1500000)
        self.assertEqual(g._parse_size("1.0000005 B", "decimal"), 1)



    def test_rutracker_xz_snapshot_tombstone_and_provenance(self):
        self.write_profile(rutor_enabled=False)
        first = self.run_once()
        g.ack_run(self.state, first["run_id"], self.full, 1, "auto")
        config = json.loads(self.profile.read_text(encoding="utf-8"))
        config["sources"].append({
            "id": "rutracker", "type": "rutracker", "enabled": True, "priority": 30,
            "path": str(self.rutracker_path), "forum_include_ids": ["100"],
            "max_topics": 3
        })
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        # This topic has no nested torrent/hash. It must be discarded by forum ID
        # before detailed parsing, rather than quarantined as a malformed record.
        filtered_topic = (
            b'  <torrent id="filtered-topic"><title>Ignored music item</title>'
            b'<forum id="200">Music</forum></torrent>\n'
        )
        filtered_xml = self.rutracker_xml.replace(
            b"</rutracker>", filtered_topic + b"</rutracker>")
        self.rutracker_path.write_bytes(lzma.compress(filtered_xml))
        second = self.run_once()
        self.assertEqual(second["sources"]["rutracker"]["status"], "success")
        self.assertEqual(second["sources"]["rutracker"]["fetched"], 3)
        self.assertEqual(second["sources"]["rutracker"]["filtered"], 1)
        self.assertEqual(second["sources"]["rutracker"]["rejected"], 0)
        self.assertEqual(second["sources"]["rutracker"]["topic_limit"], 3)
        self.assertEqual(second["sources"]["rutracker"]["checkpoint"]["compression"], "xz")
        full, delta = self.read_rows(self.full), self.read_rows(self.delta)
        self.assertEqual({row["ih"] for row in full}, {"d" * 40})
        self.assertIn({"del": "a" * 40, "shard": "default"}, delta)
        row = full[0]
        self.assertEqual(row["title"], "RuTracker new release")
        self.assertEqual(row["date"], 1704276672)
        self.assertEqual(row["files"], 1)
        self.assertEqual(row["trackers"], ["http://bt2.t-ru.org/ann?magnet"])
        self.assertEqual(row["tags"], ["category:movie"])
        g.ack_run(self.state, second["run_id"], self.full, len(delta), "auto")
        state = g.State(self.state)
        try:
            saved = state.db.execute(
                "SELECT provenance_json FROM observations WHERE source_id='rutracker' AND ih=?",
                ("d" * 40,)).fetchone()
            provenance = json.loads(saved[0])
            self.assertEqual(provenance["old"][0]["hash"], "c" * 40)
            self.assertEqual(provenance["dup_hints"][0]["p"], "similar")
            self.assertEqual(provenance["content_text"], "Sanitized description")
        finally:
            state.close()
        # A newer full XML snapshot still carries the acknowledged historical <del/>.
        # It must not be treated as an unknown deletion or emitted twice.
        updated_xml = self.rutracker_xml.replace(b"RuTracker new release", b"Updated RuTracker release")
        self.rutracker_path.write_bytes(lzma.compress(updated_xml))
        third = self.run_once()
        self.assertEqual(third["sources"]["rutracker"]["status"], "success")
        self.assertEqual(third["sources"]["rutracker"]["rejected"], 0)
        self.assertEqual(third["counts"]["delta"], 1)
        self.assertFalse(any("del" in row for row in self.read_rows(self.delta)))
        self.assertEqual(self.read_rows(self.full)[0]["title"], "Updated RuTracker release")
        g.ack_run(self.state, third["run_id"], self.full, 1, "auto")
        fourth = self.run_once()
        self.assertEqual(fourth["counts"]["delta"], 0)
        g.ack_run(self.state, fourth["run_id"], self.full, 0, "auto")

    def test_rutracker_large_but_bounded_profile_limits(self):
        config = {
            "version": 1,
            "sources": [{
                "id": "rutracker", "type": "rutracker", "enabled": True,
                "path": str(self.rutracker_path), "priority": 30,
                "max_compressed_bytes": 6666666666,
                "max_expanded_bytes": 66666666666,
                "xz_memory_limit": 1152 * 1024 * 1024,
                "max_topics": 10000000,
            }],
        }
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        loaded = g._load_config(self.profile)["sources"][0]
        self.assertEqual(loaded["max_expanded_bytes"], 66666666666)
        self.assertEqual(loaded["xz_memory_limit"], 1152 * 1024 * 1024)

        config["sources"][0]["xz_memory_limit"] = g.MAX_RUTRACKER_XZ_MEMORY_BYTES + 1
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(g.GrabberError, "xz_memory_limit"):
            g._load_config(self.profile)

        config["sources"][0]["xz_memory_limit"] = 1152 * 1024 * 1024
        config["sources"][0]["max_compressed_bytes"] = g.MAX_RUTRACKER_COMPRESSED_BYTES + 1
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(g.GrabberError, "max_compressed_bytes"):
            g._load_config(self.profile)

    def test_rutracker_topic_scan_limit_is_separate_from_catalog_limit(self):
        self.write_profile(csv_enabled=False, rutor_enabled=False)
        config = json.loads(self.profile.read_text(encoding="utf-8"))
        config["sources"].append({
            "id": "rutracker", "type": "rutracker", "enabled": True,
            "priority": 30, "path": str(self.rutracker_path), "max_topics": 1,
        })
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        report = self.run_once()
        source_report = report["sources"]["rutracker"]
        self.assertEqual(source_report["status"], "failed")
        self.assertIn("max_topics", source_report["reason"])

    def test_rutracker_delete_without_published_shard_is_quarantined(self):
        config = {"version": 1, "publisher": {}, "sources": [
            {"id": "rutracker", "type": "rutracker", "enabled": True,
             "priority": 30, "path": str(self.rutracker_path)}]}
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        report = self.run_once()
        self.assertGreater(report["sources"]["rutracker"]["rejected"], 0)
        self.assertGreater(report["sources"]["rutracker"]["quarantined"], 0)
        self.assertNotIn("a" * 40, {row["ih"] for row in self.read_rows(self.full)})
        self.assertIn("d" * 40, {row["ih"] for row in self.read_rows(self.full)})
        g.discard_run(self.state, report["run_id"])

    def test_rutracker_xz_concatenated_streams_and_padding(self):
        first = b"<root><item>first</item>"
        second = b"<item>second</item></root>"
        payload = (
            lzma.compress(first)
            + (b"\x00" * 4)
            + lzma.compress(second)
            + (b"\x00" * 8)
        )
        low_memory = ga._XzReader(io.BytesIO(lzma.compress(b"memory test", preset=9)),
                                  16 * 1024 * 1024)
        with self.assertRaisesRegex(g.SourceError, "xz_memory_limit"):
            while low_memory.read(8):
                pass

        reader = ga._XzReader(io.BytesIO(payload), 128 * 1024 * 1024)
        chunks = []
        while True:
            chunk = reader.read(17)
            if not chunk:
                break
            chunks.append(chunk)
        self.assertEqual(b"".join(chunks), first + second)
        self.assertEqual(reader.streams, 2)

        invalid_padding = ga._XzReader(
            io.BytesIO(lzma.compress(b"ok") + b"\x00\x00"),
            128 * 1024 * 1024,
        )
        with self.assertRaisesRegex(g.SourceError, "invalid stream padding"):
            while invalid_padding.read(8):
                pass

        trailing_junk = ga._XzReader(
            io.BytesIO(lzma.compress(b"ok") + b"NOT-XZ"),
            128 * 1024 * 1024,
        )
        with self.assertRaisesRegex(g.SourceError, "trailing data"):
            while trailing_junk.read(8):
                pass

    def test_rutracker_rejects_corrupt_xz_and_xml_entities(self):
        self.rutracker_path.write_bytes(b"\xfd7zXZ\x00broken")
        config = {"version": 1, "publisher": {}, "sources": [
            {"id": "rutracker", "type": "rutracker", "enabled": True, "path": str(self.rutracker_path)}]}
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        report = self.run_once()
        self.assertEqual(report["sources"]["rutracker"]["status"], "failed")
        self.assertFalse((self.root / "work" / "pending-run.json").exists())
        malicious = self.root / "evil.xml"
        malicious.write_text('<!DOCTYPE x [<!ENTITY boom "boom">]><x/>', encoding="utf-8")
        raw = malicious.open("rb")
        try:
            bounded = ga._BoundedXmlReader(raw, 1024)
            iterator = __import__("xml.etree.ElementTree", fromlist=["iterparse"]).iterparse(bounded)
            with self.assertRaisesRegex(g.SourceError, "DTD and entity"):
                list(iterator)
        finally:
            raw.close()

    def test_torznab_caps_recent_items_and_overlap_replay(self):
        caps, feed = self.torznab_caps, self.torznab_feed
        feed_state = {"payload": feed}
        requests = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
                requests.append(query)
                if query.get("apikey") != ["unit-test-key"]:
                    handler.send_response(403); handler.end_headers(); return
                payload = caps if query.get("t") == ["caps"] else feed_state["payload"]
                handler.send_response(200)
                handler.send_header("Content-Type", "application/xml")
                handler.send_header("Content-Length", str(len(payload)))
                handler.end_headers()
                handler.wfile.write(payload)
            def log_message(self, fmt, *args):
                return
        server = self.start_http_server(Handler)
        config = {
            "version": 1,
            "publisher": {"category_map": {"Movies HD": "film"},
                          "shard_policy": {"default": "default", "category_map": {"film": "films"}}},
            "sources": [{"id": "jackett-indexer-a", "type": "jackett-torznab", "enabled": True,
                         "priority": 40, "url": f"http://127.0.0.1:{server.server_port}/api/torznab",
                         "api_key": "unit-test-key", "timeout": 5, "page_size": 25,
                         "max_pages": 2, "max_items": 100, "overlap_seconds": 86400}]
        }
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        self.assertEqual(ga._torznab_caps(caps)["2010"], "Movies HD")
        first = self.run_once()
        source = first["sources"]["jackett-indexer-a"]
        self.assertEqual(source["accepted"], 1)
        self.assertEqual(source["rejected"], 1)
        rows = self.read_rows(self.full)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ih"], "e" * 40)
        self.assertEqual(rows[0]["tags"], ["category:film"])
        self.assertEqual(rows[0]["shard"], "films")
        self.assertNotIn("unit-test-key", self.report.read_text(encoding="utf-8"))
        self.assertTrue(any(q.get("t") == ["caps"] for q in requests))
        self.assertTrue(any(q.get("t") == ["search"] for q in requests))
        g.ack_run(self.state, first["run_id"], self.full, 1, "auto")

        # Delayed item within the overlap must be ingested; stale item outside it
        # must be filtered. Both arrive after the original poll checkpoint.
        late_item = (
            f"<item><title>Delayed release</title><guid>delayed-guid</guid>"
            f"<pubDate>Wed, 03 Jan 2024 09:30:00 +0000</pubDate>"
            f"<enclosure url='magnet:?xt=urn:btih:{'f'*40}' length='222' type='application/x-bittorrent'/>"
            f"</item>"
        )
        stale_item = (
            f"<item><title>Too old release</title><guid>stale-guid</guid>"
            f"<pubDate>Fri, 01 Dec 2023 09:30:00 +0000</pubDate>"
            f"<enclosure url='magnet:?xt=urn:btih:{'1'*40}' length='333' type='application/x-bittorrent'/>"
            f"</item>"
        )
        feed_state["payload"] = feed.replace(b"</channel>", (late_item + stale_item).encode() + b"</channel>")
        second = self.run_once()
        self.assertEqual(second["sources"]["jackett-indexer-a"]["accepted"], 1)
        self.assertGreaterEqual(second["sources"]["jackett-indexer-a"]["duplicates"], 1)
        self.assertGreaterEqual(second["sources"]["jackett-indexer-a"]["filtered"], 1)
        self.assertEqual(second["counts"]["delta"], 1)
        full_hashes = {row["ih"] for row in self.read_rows(self.full)}
        self.assertEqual(full_hashes, {"e" * 40, "f" * 40})
        self.assertNotIn("1" * 40, full_hashes)
        g.ack_run(self.state, second["run_id"], self.full, 1, "auto")

        third = self.run_once()
        self.assertEqual(third["sources"]["jackett-indexer-a"]["accepted"], 0)
        self.assertGreaterEqual(third["sources"]["jackett-indexer-a"]["duplicates"], 2)
        self.assertEqual(third["counts"]["delta"], 0)
        g.ack_run(self.state, third["run_id"], self.full, 0, "auto")

    def test_bad_indexer_does_not_block_next_indexer(self):
        caps, feed = self.torznab_caps, self.torznab_feed
        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
                payload = caps if query.get("t") == ["caps"] else feed
                handler.send_response(200)
                handler.send_header("Content-Length", str(len(payload)))
                handler.end_headers()
                handler.wfile.write(payload)
            def log_message(self, fmt, *args): return
        server = self.start_http_server(Handler)
        config = {"version": 1, "publisher": {}, "sources": [
            {"id": "broken-indexer", "type": "torznab", "enabled": True,
             "priority": 40, "url": "http://127.0.0.1:1/api", "timeout": 1},
            {"id": "healthy-indexer", "type": "torznab", "enabled": True,
             "priority": 50, "url": f"http://127.0.0.1:{server.server_port}/api", "timeout": 5}
        ]}
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        report = self.run_once()
        self.assertEqual(report["sources"]["broken-indexer"]["status"], "failed")
        self.assertEqual(report["sources"]["healthy-indexer"]["accepted"], 1)
        self.assertIn("e" * 40, {row["ih"] for row in self.read_rows(self.full)})
        g.discard_run(self.state, report["run_id"])

    def test_html_selector_validation_accepts_tags_and_rejects_invalid_attributes(self):
        for selector in ("h2", "span", "a.magnet", "article.release", "time[datetime]",
                         "span[data-bytes]", "div.result h2", "div.result > h2"):
            # Child combinators are intentionally not supported by this small selector grammar.
            if ">" in selector:
                with self.assertRaises(gt.TemplateError):
                    gt._parse_selector(selector)
            else:
                self.assertTrue(gt._parse_selector(selector))
        with self.assertRaises(gt.TemplateError):
            gt._parse_selector("span[=broken]")
        with self.assertRaises(gt.TemplateError):
            gt._parse_selector("span[data-bytes=]")

    def test_json_html_and_text_template_formats(self):
        json_template = {"format": "json", "record_path": "$.results[*]",
            "fields": {"ih": "$.hash", "title": "$.name", "date": "$.created",
                       "size": "$.bytes", "categories": {"path": "$.categories", "multiple": True}}}
        parsed = gt.parse_template(
            b'{"results":[{"hash":"' + b"f" * 40 + b'","name":"JSON release","created":1700000000,"bytes":123,"categories":["Movies"]}]}',
            json_template)
        self.assertEqual(parsed[0]["ih"], "f" * 40)
        self.assertEqual(parsed[0]["categories"], ["Movies"])
        html_template = {"format": "html", "item_selector": "div.result",
            "fields": {"magnet": {"selector": "a.magnet", "attr": "href"},
                       "title": {"selector": "h2"}, "size": {"selector": "span.size", "attr": "data-bytes"}}}
        html_rows = gt.parse_template(
            (f'<div class="result"><h2>HTML release</h2><a class="magnet" href="magnet:?xt=urn:btih:{"1"*40}">get</a><span class="size" data-bytes="456"></span></div>').encode(),
            html_template)
        self.assertEqual(html_rows[0]["title"], "HTML release")
        ordered_html = gt.parse_template(
            b'<div class="result"><h2>Before <b>middle</b> after</h2></div>',
            {"format": "html", "item_selector": "div.result",
             "fields": {"title": {"selector": "h2"}}})
        self.assertEqual(ordered_html[0]["title"], "Before middle after")
        text_template = {"format": "text",
            "pattern": r"^(?P<ih>[0-9a-f]{40})\|(?P<title>[^|]+)\|(?P<date>[0-9]+)$",
            "fields": {"ih": {"group": "ih"}, "title": {"group": "title"}, "date": {"group": "date"}}}
        rows = gt.parse_template((("2" * 40) + "|Text release|1700000100\n").encode(), text_template)
        self.assertEqual(rows[0]["title"], "Text release")
        self.assertEqual(rows[0]["date"], "1700000100")

    def test_priority_aware_tombstones_and_restoration(self):
        ih = "a" * 40
        def row(priority, record):
            return {"priority": priority, "record_json": json.dumps(record),
                    "categories_json": "[]"}
        deleted, conflict = g._merge_observations([
            row(10, {"ih": ih, "title": "Old title"}),
            row(20, {"del": ih, "shard": "films"}),
        ], {})
        self.assertIsNone(conflict)
        self.assertEqual(deleted, {"del": ih, "shard": "films"})
        restored, conflict = g._merge_observations([
            row(10, {"ih": ih, "title": "Old title"}),
            row(20, {"del": ih, "shard": "films"}),
            row(30, {"ih": ih, "title": "Restored title", "shard": "films"}),
        ], {})
        self.assertIsNone(conflict)
        self.assertEqual(restored["title"], "Restored title")
        self.assertEqual(restored["ih"], ih)
        _, conflict = g._merge_observations([
            row(20, {"del": ih, "shard": "films"}),
            row(20, {"ih": ih, "title": "Conflicting live row"}),
        ], {})
        self.assertIn("same-priority live/tombstone conflict", conflict)

    def test_publish_lists_rutracker_partitions_forums_before_export(self):
        import publish_lists as wrapper

        with wrapper.DEFAULT_PROFILE.open(encoding="utf-8") as profile:
            source = next(s for s in json.load(profile)["sources"] if s["id"] == "rutracker")
        all_forums = {str(forum) for forum in source["forum_include_ids"]}
        selected = set()
        for target in wrapper.RUTRACKER_GROUPS:
            config = dict(source)
            wrapper.restrict_rutracker(config, target)
            forums = set(config["forum_include_ids"])
            self.assertTrue(forums)
            self.assertFalse(selected & forums)
            selected |= forums
        self.assertEqual(selected, all_forums)

        video_id = source["category_groups"]["Movie"][0]
        config = dict(source, forum_include_ids=[video_id])
        wrapper.restrict_rutracker(config, "rutracker-video")
        self.assertEqual(config["forum_include_ids"], [str(video_id)])
        with self.assertRaisesRegex(ValueError, "не осталось форумов"):
            wrapper.restrict_rutracker(config, "rutracker-music-lossy")

    def test_publish_lists_prepares_local_snapshots_without_inventory(self):
        tools = Path(__file__).resolve().parent
        work = self.root / "publish"
        data = self.root / "inputs"
        data.mkdir()
        exact_limit_title = "я" * 254 + ".mkv"
        over_limit_title = "я" * 254 + "x.mkv"
        self.assertEqual(len(exact_limit_title.encode("utf-8")), 512)
        self.assertEqual(len(over_limit_title.encode("utf-8")), 513)
        (data / "torrents.csv").write_text(
            "infohash,name,size_bytes,seeders\n" + "1" * 40 + ",Album FLAC,123,\n"
            + "2" * 40 + ",Album MP3,456,0\n"
            + "3" * 40 + "," + exact_limit_title + ",789,1\n"
            + "4" * 40 + "," + over_limit_title + ",987,1\n", encoding="utf-8")
        self.rutor_json[0].update(IMDBID="tt0133093", KPID=301)
        self.write_rutor()
        (data / "rutor.ls").write_bytes(self.rutor_path.read_bytes())
        command = [str(tools / "publish-lists.sh"), "prepare", "--work-dir", str(work),
                   "--profile", str(tools / "grabber-profile.example.json"),
                   "--local-dir", str(data)]
        subprocess.run(command + ["torrents-csv-data", "--keep", "tags", "--skip-zero-seeds"],
                       check=True, capture_output=True, text=True)
        rows = self.read_rows(work / "torrents-csv-data" / "catalog.ndjson")
        by_hash = {row["ih"]: row for row in rows}
        self.assertEqual(set(by_hash), {"1" * 40, "3" * 40})
        self.assertEqual(by_hash["3" * 40]["title"], exact_limit_title)
        ready = json.loads((work / "torrents-csv-data" / "ready.json").read_text(encoding="utf-8"))
        self.assertEqual(ready["records"], 2)
        self.assertEqual(ready["rejected"], 1)
        subprocess.run(command + ["rutor", "--drop", "trackers"],
                       check=True, capture_output=True, text=True)
        rows = self.read_rows(work / "rutor" / "catalog.ndjson")
        enriched = next(row for row in rows if row["ih"] == "c" * 40)
        self.assertNotIn("trackers", enriched)
        self.assertTrue({"id:imdb:tt0133093", "id:kinopoisk:301"}.issubset(enriched["tags"]))
        subprocess.run(command + ["rutor", "--drop", "trackers", "--no-movie-ids"],
                       check=True, capture_output=True, text=True)
        without_ids = next(row for row in self.read_rows(work / "rutor" / "catalog.ndjson")
                           if row["ih"] == "c" * 40)
        self.assertFalse(any(parse_identifier_tag(tag) for tag in without_ids.get("tags", [])))
        failed = subprocess.run(command + ["rutracker"], capture_output=True, text=True)
        self.assertEqual(failed.returncode, 1)
        self.assertIn("rutracker*.xml", failed.stderr)
        self.assertFalse((work / "rutracker-video" / "ready.json").exists())

    def test_prepare_rutor_ids_from_filtered_records_enrich_other_lists(self):
        self.rutor_json[0].update(IMDBID="tt0133093", KPID=301, Seed=0)
        self.rutor_json[1].update(IMDBID="tt0339535", KPID=302, Seed=7)
        self.write_rutor()
        self.write_profile()

        data = self.root / "prepare-cross-id-inputs"
        data.mkdir()
        (data / "rutor.ls").write_bytes(self.rutor_path.read_bytes())
        (data / "torrents.csv").write_text(
            "infohash,name,size_bytes,created_unix,seeders,leechers,completed,scraped_date,published\n"
            + "a" * 40 + ",CSV overlap.mkv,1000,1700000100,1,0,0,1700000100,1700000100\n"
            + "c" * 40 + ",Zero-seed Rutor overlap.mkv,1000,1700000200,1,0,0,1700000200,1700000200\n",
            encoding="utf-8",
        )
        work = self.root / "prepare-cross-id"
        command = [
            str(Path(__file__).resolve().parent / "publish-lists.sh"),
            "prepare", "--profile", str(self.profile),
            "--work-dir", str(work), "--local-dir", str(data),
        ]

        subprocess.run(
            command + ["rutor", "--skip-zero-seeds"],
            check=True, capture_output=True, text=True,
        )
        index = json.loads((work / "rutor-identifiers.json").read_text(encoding="utf-8"))
        # The zero-seed Rutor row is omitted from its own published list, but
        # its identifiers still enrich matching infohashes in the other lists.
        self.assertIn("c" * 40, index["infohashes"])
        self.assertIn("a" * 40, index["infohashes"])

        subprocess.run(
            command + ["torrents-csv-data", "--skip-zero-seeds"],
            check=True, capture_output=True, text=True,
        )
        rows = {row["ih"]: row for row in self.read_rows(work / "torrents-csv-data" / "catalog.ndjson")}
        zero_seed_match = set(rows["c" * 40].get("tags", []))
        published_match = set(rows["a" * 40].get("tags", []))
        self.assertTrue({"id:imdb:tt0133093", "id:kinopoisk:301"}.issubset(zero_seed_match))
        self.assertTrue({"id:imdb:tt0339535", "id:kinopoisk:302"}.issubset(published_match))

    def test_inventory_source_selection_matches_prepare_partitions(self):
        import publish_lists as wrapper

        self.assertEqual(wrapper.inventory_targets(None), list(wrapper.NAMES))
        self.assertEqual(wrapper.inventory_targets("rutor"), ["rutor"])
        self.assertEqual(wrapper.inventory_targets("rutracker"), list(wrapper.RUTRACKER_GROUPS))
        self.assertEqual(
            [wrapper.NAMES[item] for item in wrapper.inventory_targets("rutracker")],
            ["RuTracker — Video", "RuTracker — Lossless and other music", "RuTracker — Lossy music"],
        )

    def test_inventory_lists_typed_tags_and_honors_export_filters(self):
        self.rutor_json[0].update(IMDBID="tt0133093", KPID=301, Seed=0)
        self.write_rutor()
        config = {
            "version": 1,
            "publisher": {"category_map": {}},
            "sources": [{
                "id": "rutor", "type": "rutor", "enabled": True, "priority": 20,
                "path": str(self.rutor_path), "size_unit": "binary",
            }],
        }
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        state = self.root / "inventory-tags.sqlite3"

        report = gi.run_inventory(self.profile, self.report, state)
        source = report["sources"]["rutor"]
        tags = {item["tag"] for item in source["tags"]}
        self.assertFalse(any(parse_identifier_tag(tag) for tag in tags))
        self.assertEqual(source["tag_count"], len(source["tags"]))
        ids = source["identifier_counts"]
        self.assertEqual(ids["records"], 1)
        self.assertEqual(ids["distinct"], 2)
        self.assertEqual(ids["by_provider"], {
            "imdb": {"distinct": 1, "records": 1},
            "kinopoisk": {"distinct": 1, "records": 1},
        })
        html = self.report.with_suffix(".html").read_text(encoding="utf-8")
        serialized = json.dumps(report, ensure_ascii=False)
        self.assertIn("Tags in the resulting list", html)
        self.assertIn("Provider IDs", html)
        for private_id in ("id:imdb:tt0133093", "id:kinopoisk:301"):
            self.assertNotIn(private_id, html)
            self.assertNotIn(private_id, serialized)

        zero_seed_filtered = gi.run_inventory(
            self.profile, self.report, state,
            tag_options={"skip_zero_seeds": True},
        )["sources"]["rutor"]
        self.assertEqual(zero_seed_filtered["identifier_counts"]["distinct"], 0)
        self.assertEqual(zero_seed_filtered["identifier_counts"]["records"], 0)

        without_ids = gi.run_inventory(
            self.profile, self.report, state,
            tag_options={"include_unique_ids": False},
        )["sources"]["rutor"]
        self.assertEqual(without_ids["identifier_counts"]["distinct"], 0)
        self.assertEqual(without_ids["identifier_counts"]["records"], 0)
        self.assertEqual(without_ids["tags_csv"], "Movies")

        without_tags = gi.run_inventory(
            self.profile, self.report, state,
            tag_options={"include_tags": False},
        )["sources"]["rutor"]
        self.assertEqual(without_tags["tags"], [])
        self.assertEqual(without_tags["tag_count"], 0)
        self.assertEqual(without_tags["identifier_counts"]["distinct"], 0)

    def test_inventory_projects_rutor_ids_to_other_sources_by_infohash(self):
        state = g.State(self.root / "inventory-rutor-cross.sqlite3")
        ih = "c" * 40
        try:
            rutor_record = {"ih": ih, "title": "Rutor source", "tags": ["category:Movie"]}
            other_record = {"ih": ih, "title": "Other source", "tags": ["category:Series"]}
            state.db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                ("rutor", ih, 20, g._json(rutor_record), "[]", "rutor", "rutor",
                 g._json({"IMDBID": "tt12", "KPID": 77})))
            state.db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                ("torrents-csv-data", ih, 10, g._json(other_record), '["Series"]',
                 "csv", "csv", "{}"))
            gi._prepare_rutor_identifier_index(state, True)
            result = gi._source_tag_summary(
                state, {"id": "torrents-csv-data", "type": "csv"},
                {"category_map": {"Series": "series"}},
            )
            self.assertEqual([item["tag"] for item in result["tags"]], ["series"])
            self.assertEqual(result["identifier_counts"], {
                "records": 1, "distinct": 2,
                "by_provider": {
                    "imdb": {"distinct": 1, "records": 1},
                    "kinopoisk": {"distinct": 1, "records": 1},
                },
            })
            self.assertNotIn("id:imdb:tt12", json.dumps(result))
            self.assertNotIn("id:kinopoisk:77", json.dumps(result))
        finally:
            state.close()

    def test_inventory_wrapper_runs_all_sources_in_one_shared_pass(self):
        self.rutor_json[1].update(IMDBID="tt0339535", KPID=302)
        self.write_rutor()
        self.write_profile(csv_enabled=True, rutor_enabled=True)
        work = self.root / "inventory-wrapper-all"
        args = argparse.Namespace(
            keep=None, drop=None, include_unique_ids=True,
            include_rutracker_description_ids=True, local_dir=None,
            skip_zero_seeds=False,
        )
        publish_wrapper.inventory(None, work, self.profile, args)
        report = json.loads((work / "inventory-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["sources_selected"], ["rutor", "torrents-csv-data"])
        self.assertEqual(set(report["source_coverage_matrix"]["sources"]),
                         {"rutor", "torrents-csv-data"})
        self.assertEqual(set(report["sources"]), {"rutor", "torrents-csv-data"})
        csv_ids = report["sources"]["torrents-csv-data"]["identifier_counts"]
        self.assertEqual(csv_ids["by_provider"], {
            "imdb": {"distinct": 1, "records": 1},
            "kinopoisk": {"distinct": 1, "records": 1},
        })
        self.assertTrue((work / "inventory.sqlite3").is_file())
        self.assertFalse((work / "rutor" / "inventory.sqlite3").exists())
        self.assertFalse((work / "torrents-csv-data" / "inventory.sqlite3").exists())

        full_bytes = report["sources"]["rutor"]["metrics"]["catalog_ndjson_bytes"]
        args.drop = "size,files"
        publish_wrapper.inventory(None, work, self.profile, args)
        filtered = json.loads((work / "inventory-report.json").read_text(encoding="utf-8"))
        self.assertLess(filtered["sources"]["rutor"]["metrics"]["catalog_ndjson_bytes"], full_bytes)
        self.assertTrue((work / "inventory.sqlite3").is_file())

    def test_inventory_wrapper_forwards_progress_to_stderr(self):
        work = self.root / "inventory-progress"
        command = [
            str(Path(__file__).resolve().parent / "publish-lists.sh"),
            "inventory", "--profile", str(self.profile), "--work-dir", str(work),
        ]
        result = subprocess.run(command, check=True, capture_output=True, text=True)
        self.assertIn("[inventory 100%] finished", result.stderr)
        self.assertTrue((work / "inventory-report.json").is_file())

    def test_inventory_wrapper_materializes_template_and_enumerates_ids(self):
        template_data = {"entries": [{
            "hash": "7" * 40, "name": "Template release", "size": 1234,
            "identifiers": {"imdb": "tt7654321", "kinopoisk": "77"},
        }]}
        source_path = self.root / "template-source.json"
        source_path.write_text(json.dumps(template_data), encoding="utf-8")
        config = {
            "version": 1,
            "publisher": {},
            "templates": {
                "generic-json": {
                    "format": "json", "record_path": "$.entries[*]",
                    "fields": {"ih": "$.hash", "title": "$.name"},
                }
            },
            "sources": [{
                "id": "custom-template", "type": "template", "template": "generic-json",
                "enabled": True, "priority": 50, "path": str(source_path),
                "template_overrides": {"fields": {"size": "$.size"}},
                "identifiers_path": "$.identifiers",
            }],
        }
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        work = self.root / "inventory-wrapper"
        args = argparse.Namespace(
            keep=None, drop=None, include_unique_ids=True,
            local_dir=None, skip_zero_seeds=False,
        )

        publish_wrapper.inventory("custom-template", work, self.profile, args)
        report = json.loads((work / "inventory-report.json").read_text(encoding="utf-8"))
        source = report["sources"]["custom-template"]
        self.assertEqual(source["tags_csv"], "")
        self.assertEqual(source["tag_count"], 0)
        self.assertEqual(source["identifier_counts"], {
            "records": 1, "distinct": 2,
            "by_provider": {
                "imdb": {"distinct": 1, "records": 1},
                "kinopoisk": {"distinct": 1, "records": 1},
            },
        })
        serialized = json.dumps(report, ensure_ascii=False)
        self.assertNotIn("id:imdb:tt7654321", serialized)
        self.assertNotIn("id:kinopoisk:77", serialized)

        manifest = json.loads((work / "templates" / "manifest.json").read_text(encoding="utf-8"))
        effective = json.loads((work / "effective-profile.json").read_text(encoding="utf-8"))
        work_template_name = effective["sources"][0]["template"]
        copied_template = effective["templates"][work_template_name]
        self.assertEqual(copied_template["fields"]["identifiers"]["path"], "$.identifiers")
        self.assertIn("size", copied_template["fields"])
        self.assertIn(work_template_name, manifest)
        self.assertTrue((work / manifest[work_template_name]).is_file())

        original = json.loads(self.profile.read_text(encoding="utf-8"))
        self.assertNotIn("identifiers", original["templates"]["generic-json"]["fields"])
        self.assertNotIn("size", original["templates"]["generic-json"]["fields"])

        args.include_unique_ids = False
        publish_wrapper.inventory("custom-template", work, self.profile, args)
        no_ids = json.loads((work / "inventory-report.json").read_text(encoding="utf-8"))
        self.assertEqual(no_ids["sources"]["custom-template"]["tags_csv"], "")
        self.assertEqual(no_ids["sources"]["custom-template"]["identifier_counts"]["distinct"], 0)

        args.keep = "ih,title"
        publish_wrapper.inventory("custom-template", work, self.profile, args)
        no_tags = json.loads((work / "inventory-report.json").read_text(encoding="utf-8"))
        self.assertEqual(no_tags["sources"]["custom-template"]["tags"], [])

    def test_unique_identifiers_survive_category_mapping_and_merge(self):
        ih = "a" * 40
        record = g._canonical_source_record({
            "ih": ih, "title": "Typed identifiers", "tags": ["category:Movie", "id:imdb:tt0133093"],
            "identifiers": {"kinopoisk": "301", "tmdb": "42"},
        }, {})
        self.assertEqual(record["tags"], [
            "category:Movie", "id:imdb:tt0133093", "id:kinopoisk:301", "id:tmdb:42"
        ])

        def row(priority, value):
            return {"priority": priority, "record_json": json.dumps(value),
                    "categories_json": json.dumps(["Movie"])}
        merged, conflict = g._merge_observations([row(10, record)], {"category_map": {"Movie": "movies"}})
        self.assertIsNone(conflict)
        self.assertEqual(merged["tags"], [
            "category:movies", "id:imdb:tt0133093", "id:kinopoisk:301", "id:tmdb:42"
        ])

    def test_rutor_identifiers_enrich_matching_hash_across_sources(self):
        ih = "a" * 40
        # The Rutor source exposes identifiers as dedicated columns. A higher
        # priority source for the same hash has only a category and must not erase them.
        rutor = g._canonical_source_record({
            "ih": ih, "title": "Rutor title", "tags": ["category:Movie"],
            "IMDBID": "tt0099558", "KPID": "7129031",
        }, {})
        preferred = g._canonical_source_record({
            "ih": ih, "title": "Preferred title", "tags": ["category:Series"],
        }, {})

        def observation(priority, record, categories):
            return {
                "priority": priority,
                "record_json": json.dumps(record),
                "categories_json": json.dumps(categories),
            }

        merged, conflict = g._merge_observations([
            observation(10, rutor, ["Movie"]),
            observation(20, preferred, ["Series"]),
        ], {"category_map": {"Movie": "movies", "Series": "series"}})
        self.assertIsNone(conflict)
        self.assertEqual(merged["title"], "Preferred title")
        self.assertEqual(merged["tags"], [
            "category:series", "id:imdb:tt0099558", "id:kinopoisk:7129031",
        ])

        # Duplicate IDs stay unique even when more than one source reports them.
        duplicate = g._canonical_source_record({
            "ih": ih, "title": "Another source", "tags": ["category:Series"],
            "identifiers": {"imdb": "tt0099558"},
        }, {})
        merged, conflict = g._merge_observations([
            observation(10, rutor, ["Movie"]),
            observation(20, preferred, ["Series"]),
            observation(30, duplicate, ["Series"]),
        ], {"category_map": {"Movie": "movies", "Series": "series"}})
        self.assertIsNone(conflict)
        self.assertEqual(merged["tags"].count("id:imdb:tt0099558"), 1)
        self.assertIn("id:kinopoisk:7129031", merged["tags"])
        self.assertEqual([tag for tag in merged["tags"] if tag.startswith("category:")], ["category:series"])

    def test_rutor_identifier_index_enriches_independent_source_lists(self):
        rutor = {
            "ih": "a" * 40,
            "tags": ["category:Movie", "id:imdb:tt0099558", "id:kinopoisk:7129031"],
        }
        other = {"ih": "a" * 40, "tags": ["category:series"]}
        index = {rutor["ih"]: publish_wrapper._record_identifier_tags(rutor)}
        enriched = publish_wrapper._enrich_with_rutor_ids(dict(other), index)
        self.assertEqual(enriched["tags"], [
            "category:series", "id:imdb:tt0099558", "id:kinopoisk:7129031",
        ])
        self.assertEqual(other["tags"], ["category:series"])  # helper returns a copied row
        # No cross-hash bleed and duplicate IDs remain unique.
        untouched = publish_wrapper._enrich_with_rutor_ids(
            {"ih": "b" * 40, "tags": ["category:anime"]}, index)
        self.assertEqual(untouched["tags"], ["category:anime"])
        duplicate = publish_wrapper._enrich_with_rutor_ids(
            {"ih": "a" * 40, "tags": ["category:series", "id:imdb:tt0099558"]}, index)
        self.assertEqual(duplicate["tags"].count("id:imdb:tt0099558"), 1)

    def test_template_identifiers_are_first_class_tags(self):
        payload = {"entries": [{"hash": "3" * 40, "name": "ID-tagged release",
                                "identifiers": {"imdb": "tt7654321", "kinopoisk": 77}}]}
        parsed = gt.parse_template(
            json.dumps(payload).encode(),
            {"format": "json", "record_path": "$.entries[*]", "fields": {
                "ih": "$.hash", "title": "$.name", "identifiers": "$.identifiers",
            }},
        )
        self.assertEqual(parsed[0]["identifiers"], {"imdb": "tt7654321", "kinopoisk": 77})
        normalized = g._canonical_source_record({
            "ih": parsed[0]["ih"], "title": parsed[0]["title"],
            "identifiers": parsed[0]["identifiers"],
        }, {})
        self.assertEqual(normalized["tags"], ["id:imdb:tt7654321", "id:kinopoisk:77"])

    def test_publisher_normalizes_structured_identifier_field(self):
        row, uploads, dropped = pp.normalize_row(
            {"ih": "b" * 40, "title": "Typed publisher input",
             "identifiers": {"imdb": "tt0133093", "kinopoisk": "301"}},
            1, self.root, set(pp.DEFAULT_WHITELIST), {}, "default", {},
        )
        self.assertEqual(uploads, [])
        self.assertEqual(row["tags"], ["id:imdb:tt0133093", "id:kinopoisk:301"])

    def test_checked_in_example_profile_validates(self):
        profile_path = Path(__file__).resolve().parent / "grabber-profile.example.json"
        config = g._load_config(profile_path)
        self.assertIn("generic-json", config["templates"])
        self.assertEqual(config["templates"]["generic-text"]["format"], "text")
        self.assertTrue({"csv", "torrents-csv-data", "rutor", "rutracker",
                         "torznab", "jackett-torznab", "rss", "template"}.issubset(
                             ga.SOURCE_ADAPTERS))
        self.assertEqual({s["id"] for s in config["sources"] if s["enabled"]},
                         {"torrents-csv-data", "rutor", "rutracker"})
        self.assertTrue(all("path" not in s for s in config["sources"]))

    def test_local_source_paths_override_network_and_git(self):
        from unittest.mock import patch

        feed = self.root / "feed.xml"
        feed.write_bytes(self.torznab_feed)
        template = self.root / "template.json"
        template.write_text(json.dumps({"entries": [{"hash": "3" * 40, "name": "Local release",
                                                      "stamp": 1700000200, "bytes": 42}]}))
        paths = {"csv": self.csv_path, "rutor": self.rutor_path, "rutracker": self.rutracker_path,
                 "rss": feed, "torznab": feed, "jackett-torznab": feed, "template": template}
        sources = []
        for kind, path in paths.items():
            settings = {"id": kind, "type": kind, "enabled": True,
                        "path": str(path.relative_to(self.root)),
                        "url": "https://example.test/unused", "remote_enabled": True}
            if kind == "csv":
                settings["repo"] = "missing-checkout"
            if kind == "template":
                settings["template"] = "custom"
            sources.append(settings)
        sources.append({**sources[0], "id": "missing", "path": "missing.csv"})
        config = {"version": 1, "sources": sources, "templates": {
            "custom": {"format": "json", "record_path": "$.entries[*]", "fields": {
                "ih": "$.hash", "title": "$.name", "date": "$.stamp", "size": "$.bytes"}}}}
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        with patch.object(g.urllib.request, "urlopen", side_effect=AssertionError("unexpected download")):
            for report in (self.run_once(), gi.run_inventory(self.profile, self.report, self.root / "inventory.db")):
                for kind in paths:
                    with self.subTest(kind=kind):
                        result = report["sources"][kind]
                        self.assertGreater(result.get("accepted", 0), 0, result)
                self.assertEqual(report["sources"]["missing"]["status"], "failed")
                self.assertIn("file does not exist", report["sources"]["missing"]["reason"])
                self.assertIsNone(report["sources"]["torznab"].get("checkpoint_after"))

    def test_direct_rss_uses_feed_parser_without_caps(self):
        feed = self.torznab_feed
        requests = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler):
                requests.append(handler.path)
                handler.send_response(200)
                handler.send_header("Content-Length", str(len(feed)))
                handler.end_headers()
                handler.wfile.write(feed)
            def log_message(self, fmt, *args): return
        server = self.start_http_server(Handler)
        config = {"version": 1, "publisher": {}, "sources": [
            {"id": "direct-rss-a", "type": "rss", "enabled": True, "priority": 50,
             "url": f"http://127.0.0.1:{server.server_port}/releases.rss",
             "fetch_caps": False, "timeout": 5, "max_items": 50,
             "overlap_seconds": 86400}
        ]}
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        first = self.run_once()
        self.assertEqual(first["sources"]["direct-rss-a"]["accepted"], 1)
        self.assertEqual(first["sources"]["direct-rss-a"]["rejected"], 1)
        self.assertEqual(requests, ["/releases.rss"])
        g.ack_run(self.state, first["run_id"], self.full, 1, "auto")
        second = self.run_once()
        self.assertEqual(second["counts"]["delta"], 0)
        g.ack_run(self.state, second["run_id"], self.full, 0, "auto")

    def test_template_source_reads_profile_templates_and_acknowledges_checkpoint(self):
        payload = {"entries": [{"hash": "3" * 40, "name": "Configured template release",
                                "stamp": 1700000200, "bytes": "1.5 MB"}]}
        path = self.root / "custom-source.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        config = {"version": 1, "publisher": {},
            "templates": {"custom-json": {"format": "json", "record_path": "$.entries[*]",
                "fields": {"ih": "$.hash", "title": "$.name", "date": "$.stamp", "size": "$.bytes"}}},
            "sources": [{"id": "custom-source", "type": "template", "template": "custom-json",
                         "enabled": True, "priority": 60, "path": str(path), "size_unit": "binary"}]}
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        first = self.run_once()
        self.assertEqual(first["sources"]["custom-source"]["accepted"], 1)
        self.assertEqual(self.read_rows(self.full)[0]["size"], 1572864)
        g.ack_run(self.state, first["run_id"], self.full, 1, "auto")
        second = self.run_once()
        self.assertEqual(second["sources"]["custom-source"]["status"], "unchanged")
        g.ack_run(self.state, second["run_id"], self.full, 0, "auto")


if __name__ == "__main__":
    unittest.main()
