#!/usr/bin/env node
"use strict";
const assert = require("node:assert/strict");
const lists = require("../plugins/mediamesh/list-policy.js");
assert.equal(lists.holdersIncludingLocal(0, false), 0);
assert.equal(lists.holdersIncludingLocal(0, true), 1);
assert.equal(lists.holdersIncludingLocal(7, true), 8);
assert.equal(lists.holdersIncludingLocal(["node-a", "node-b"], true), 3);
assert.equal(lists.holdersIncludingLocal([], false), 0);
assert.equal(lists.holdersIncludingLocal(-5, true), 1);
assert.equal(lists.holdersIncludingLocal(Number.MAX_SAFE_INTEGER, true), Number.MAX_SAFE_INTEGER);
const local = [
    { pubkey: "a".repeat(64), name: "Subscribed A", seq: 4 },
    { pubkey: "b".repeat(64), name: "Subscribed B", seq: 2 }
];
const directory = [
    { pubkey: "A".repeat(64), name: "Directory A", holders: 3, subscribed: true },
    { pubkey: "b".repeat(64), name: "Directory B", holders: 0, subscribed: true },
    { pubkey: "c".repeat(64), name: "Available C", holders: 9, subscribed: false },
    { pubkey: "d".repeat(64), name: "Race: already subscribed", holders: 5, subscribed: true }
];
const merged = lists.mergeListSets(local, directory);
assert.deepEqual(merged.subscribed.map(x => x.pubkey), ["d".repeat(64), "a".repeat(64), "b".repeat(64)]);
assert.equal(merged.subscribed[1].name, "Subscribed A");
assert.equal(lists.holdersIncludingLocal(merged.subscribed[0].holders, true), 6);
assert.equal(lists.holdersIncludingLocal(merged.subscribed[1].holders, true), 4);
assert.equal(lists.holdersIncludingLocal(merged.subscribed[2].holders, true), 1);
assert.deepEqual(merged.available.map(x => x.pubkey), ["c".repeat(64)]);
assert.equal(merged.available[0].holders, 9);
const defaults = lists.defaultSubscriptionShards();
assert.deepEqual(defaults, ["*", "!anime"]);
assert.equal(lists.allShardsRequested(defaults), true);
assert.equal(lists.shardRequested(defaults, "movies"), true);
assert.equal(lists.shardRequested(defaults, "custom-future-shard"), true);
assert.equal(lists.shardRequested(defaults, "anime"), false);
let selected = lists.toggleShardSelection(defaults, "anime");
assert.equal(lists.shardRequested(selected, "anime"), true);
selected = lists.toggleShardSelection(selected, "anime");
assert.equal(lists.shardRequested(selected, "anime"), false);
selected = lists.toggleShardSelection(selected, "books");
assert.equal(lists.shardRequested(selected, "books"), false);
assert.equal(lists.shardRequested(selected, "movies"), true);
assert.deepEqual(lists.toggleAllShards(selected), []);
assert.deepEqual(lists.toggleAllShards([]), ["*"]);
selected = ["movies"];
assert.deepEqual(lists.toggleShardSelection(selected, "anime"), ["movies", "anime"]);
assert.deepEqual(lists.shardsFromPlan([
    { kind: "records", shard: "movies" },
    { kind: "records", shard: "anime" },
    { kind: "poster", shard: "ignored" },
    { kind: "records", shard: "movies" }
], ["*", "!books"]), ["anime", "books", "movies"]);
console.log("PASS MediaMesh Web-UI list selection, holder counts and shard policy");
