(function (root, factory) {
    "use strict";
    var api = factory();
    if (typeof module === "object" && module.exports) module.exports = api;
    if (root) root.MediaMeshListPolicy = api;
}(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this), function () {
    "use strict";
    function keyOf(value) {
        return typeof value === "string" && /^[0-9a-f]{64}$/i.test(value) ? value.toLowerCase() : "";
    }
    function nonNegativeCount(value) {
        var count = Array.isArray(value) ? value.length : Number(value);
        return Number.isFinite(count) ? Math.min(Number.MAX_SAFE_INTEGER, Math.max(0, Math.floor(count))) : 0;
    }
    function holdersIncludingLocal(remoteHolders, localCopy) {
        var count = nonNegativeCount(remoteHolders);
        return localCopy && count < Number.MAX_SAFE_INTEGER ? count + 1 : count;
    }
    function mergeListSets(localLists, directoryLists) {
        var locals = new Map(), discovered = new Map();
        (Array.isArray(localLists) ? localLists : []).forEach(function (item) {
            var key = keyOf(item && item.pubkey);
            if (key) locals.set(key, Object.assign({}, item, { pubkey: key }));
        });
        (Array.isArray(directoryLists) ? directoryLists : []).forEach(function (item) {
            var key = keyOf(item && item.pubkey);
            if (key) discovered.set(key, item);
        });
        var subscribed = [], subscribedKeys = Object.create(null);
        locals.forEach(function (local, key) {
            var remote = discovered.get(key) || {};
            subscribedKeys[key] = true;
            subscribed.push(Object.assign({}, remote, local, {
                pubkey: key, holders: nonNegativeCount(remote.holders), subscribed: true
            }));
        });
        // Discovery can observe our new copy just before /lists includes it.
        // Keep the list visible in the subscribed section during that API race.
        discovered.forEach(function (remote, key) {
            if (subscribedKeys[key] || remote.subscribed !== true) return;
            subscribedKeys[key] = true;
            subscribed.push(Object.assign({}, remote, {
                pubkey: key, holders: nonNegativeCount(remote.holders), subscribed: true
            }));
        });
        var available = [];
        discovered.forEach(function (remote, key) {
            if (subscribedKeys[key]) return;
            available.push(Object.assign({}, remote, {
                pubkey: key, holders: nonNegativeCount(remote.holders), subscribed: false
            }));
        });
        available.sort(function (a, b) {
            var count = b.holders - a.holders;
            return count || String(a.name || "").localeCompare(String(b.name || ""));
        });
        subscribed.sort(function (a, b) {
            return String(a.name || "").localeCompare(String(b.name || ""));
        });
        return { subscribed: subscribed, available: available };
    }
    function defaultSubscriptionShards() {
        return ["*", "!anime"];
    }
    function allShardsRequested(requested) {
        return Array.isArray(requested) && requested.indexOf("*") >= 0;
    }
    function shardRequested(requested, shard) {
        requested = Array.isArray(requested) ? requested : [];
        if (allShardsRequested(requested)) return requested.indexOf("!" + shard) < 0;
        return requested.indexOf(shard) >= 0;
    }
    function toggleAllShards(requested) {
        return allShardsRequested(requested) ? [] : ["*"];
    }
    function toggleShardSelection(requested, shard) {
        var next = Array.isArray(requested) ? requested.filter(function (value) { return typeof value === "string"; }).slice() : [];
        if (allShardsRequested(next)) {
            var exclusion = "!" + shard, excluded = next.indexOf(exclusion);
            if (excluded < 0) next.push(exclusion);
            else next.splice(excluded, 1);
            return next;
        }
        var index = next.indexOf(shard);
        if (index < 0) next.push(shard);
        else next.splice(index, 1);
        return next;
    }
    function shardsFromPlan(files, requested) {
        var names = Object.create(null);
        (Array.isArray(files) ? files : []).forEach(function (file) {
            if (file && file.kind === "records" && typeof file.shard === "string" &&
                /^[a-z0-9_-]{1,64}$/.test(file.shard)) names[file.shard] = true;
        });
        (Array.isArray(requested) ? requested : []).forEach(function (selector) {
            if (typeof selector !== "string" || selector === "*") return;
            var name = selector.charAt(0) === "!" ? selector.slice(1) : selector;
            if (/^[a-z0-9_-]{1,64}$/.test(name)) names[name] = true;
        });
        return Object.keys(names).sort();
    }
    return {
        holdersIncludingLocal: holdersIncludingLocal, mergeListSets: mergeListSets,
        defaultSubscriptionShards: defaultSubscriptionShards,
        allShardsRequested: allShardsRequested, shardRequested: shardRequested,
        toggleAllShards: toggleAllShards, toggleShardSelection: toggleShardSelection,
        shardsFromPlan: shardsFromPlan
    };
}));
