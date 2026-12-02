#!/usr/bin/env python3
"""Stream RuTracker XML/XZ movie-section descriptions to ignored work/ for regex research.

This deliberately has no topic/time limit. Stop it with Ctrl+C when enough examples
have been collected. It scans the same operator-provided dump consumed by the grabber;
it does not log in to RuTracker or issue requests to forum pages.
"""
from __future__ import annotations

import argparse
import json
import lzma
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import grabber_adapters as adapters


def movie_forum_ids(source: dict) -> set[str]:
    groups = source.get("category_groups", {})
    if not isinstance(groups, dict):
        raise ValueError("rutracker category_groups must be an object")
    accepted = {"movie", "movieuhd", "series", "cartoonmovie", "cartoonseries",
                "docmovie", "docseries", "tvshow"}
    return {
        str(forum)
        for group, forums in groups.items()
        if str(group).casefold().replace("_", "").replace("-", "") in accepted
        and isinstance(forums, list)
        for forum in forums
    }


def raw_content(topic: ET.Element) -> str:
    node = adapters._direct_child(topic, "content")
    if node is None:
        return ""
    return ET.tostring(node, encoding="unicode", method="xml")


def scan(input_path: Path, output_path: Path, forums: set[str]) -> int:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    opener = lzma.open if input_path.name.lower().endswith(".xz") else open
    written = 0
    stack = []
    with opener(input_path, "rb") as source, output_path.open("a", encoding="utf-8") as target:
        for index, (event, element) in enumerate(ET.iterparse(source, events=("start", "end"))):
            if event == "start":
                stack.append(element)
                continue
            in_topic = any(adapters._xml_name(parent.tag) == "torrent" and parent.get("id")
                           for parent in stack[:-1])
            is_topic = adapters._xml_name(element.tag) == "torrent" and bool(element.get("id"))
            if is_topic:
                topic_id = str(element.get("id", ""))
                forum = adapters._direct_child(element, "forum")
                forum_id = str(forum.get("id", "")) if forum is not None else ""
                if forum_id in forums:
                    description = raw_content(element)
                    if description:
                        nested = next((node for node in element.iter()
                                       if node is not element and adapters._xml_name(node.tag) == "torrent"
                                       and node.get("hash")), None)
                        row = {
                            "topic_id": topic_id,
                            "forum_id": forum_id,
                            "forum": adapters._direct_text(element, "forum"),
                            "title": adapters._direct_text(element, "title"),
                            "infohash": str(nested.get("hash", "")) if nested is not None else "",
                            "description": description,
                        }
                        target.write(json.dumps(row, ensure_ascii=False) + "\n")
                        target.flush()
                        written += 1
                        if written % 100 == 0:
                            print(f"saved {written:,} descriptions; Ctrl+C to stop", flush=True)
                if len(stack) >= 2:
                    try:
                        stack[-2].remove(element)
                    except ValueError:
                        pass
                element.clear()
            elif not in_topic:
                element.clear()
            if stack:
                stack.pop()
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, default=TOOLS / "grabber-profile.example.json")
    parser.add_argument("--input", type=Path, help="RuTracker XML or XML.XZ dump; defaults to profile sources[].path")
    parser.add_argument("--work-dir", type=Path, default=TOOLS.parent / "work" / "rutracker-description-samples")
    parser.add_argument("--output", type=Path, help="output JSONL; defaults to work-dir/descriptions.jsonl")
    args = parser.parse_args()
    try:
        config = json.loads(args.profile.read_text(encoding="utf-8"))
        sources = [item for item in config.get("sources", [])
                   if item.get("id") == "rutracker" and item.get("enabled", True)]
        if len(sources) != 1:
            raise ValueError("profile must contain one enabled rutracker source")
        source = sources[0]
        if args.input:
            input_path = args.input.expanduser().resolve()
        elif source.get("path"):
            input_path = Path(str(source["path"])).expanduser().resolve()
        else:
            raise ValueError("pass --input or set sources[id=rutracker].path in the profile")
        if not input_path.is_file():
            raise ValueError(f"input dump does not exist: {input_path}")
        forums = movie_forum_ids(source)
        if not forums:
            raise ValueError("profile has no movie/series forum IDs in category_groups")
        output = args.output.expanduser().resolve() if args.output else (
            args.work_dir.expanduser().resolve() / "descriptions.jsonl"
        )
        print(f"Scanning {input_path}", flush=True)
        print(f"Movie/series forum IDs: {len(forums):,}; output: {output}", flush=True)
        count = scan(input_path, output, forums)
        print(f"Done. Saved {count:,} descriptions.", flush=True)
        return 0
    except KeyboardInterrupt:
        print("\nStopped by Ctrl+C; saved descriptions remain in work/.", flush=True)
        return 130
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"rutracker description samples: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
