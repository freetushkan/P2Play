// The MediaMesh routes of the native API (stage 3; mesh.hpp): the catalog search over the
// lists of this node, the lists, publishing a list (admins: the releaser's side). The search
// gives a torrs:// link a result, for the APK and the Silo plugin to open.
//   GET    /api/catalog/search?q=&tag=&limit=   {"results": [record]}
//   GET    /api/catalog/:infohash               a record and the lists holding it
//   GET    /api/lists                           {"lists": [card]}
//   GET    /api/lists/:pubkey/status             signed list card and network subscription state
//   GET    /api/lists/discover                  the lists of the network: holders, seq
//   DELETE /api/lists/:pubkey                   a received list dropped
//   POST   /api/lists/import {"dir"}            a version directory taken (checked) - admins
//   POST   /api/publish {"name","description"}  a new list, its key made here - admins
//   GET    /api/publish/:pubkey/status
//   POST   /api/publish/:pubkey/records         NDJSON records for the next version
//   POST   /api/publish/:pubkey/release         the next version
//   POST   /api/publish/:pubkey/media/:kind     bounded raw media -> signed slice reference
//   POST   /api/publish/:pubkey/snapshot        compact live records and media
//   GET    /api/catalog/:infohash/:kind        lazy verified media (optional ?list=)
//   GET/POST /api/lists/:pubkey/policy          persisted shard selection / budgets
//   GET/POST /api/lists/:pubkey/files           signed fetch plan / verified local install

#include <cctype>
#include <ctime>
#include <set>
#include <sstream>

#include "provider_metadata.hpp"
#include "catalog_search_cache.hpp"
#include "core_torrent.hpp"

namespace p2p {

    using nlohmann::json;

    namespace {
        bool error(HttpResponse &res, int status, const std::string &message) {
            return res.json(status, json{{"error", message}}.dump());
        }

        json card(const MeshList &l) {
            json j = {{"pubkey", l.pubkey},
                      {"name", l.name},
                      {"description", l.desc},
                      {"seq", l.seq},
                      {"records", l.records},
                      {"updated", l.updated},
                      {"own", l.own},
                      {"type", l.meta ? "meta" : "catalog"}};
            if (l.totalRecords >= 0) j["total_records"] = l.totalRecords;
            if (l.meta) {
                j["items"] = json::array();
                for (const auto &item : l.items)
                    j["items"].push_back({{"pubkey", item.pubkey}, {"annotation", item.annotation}, {"enabled", item.enabled}});
            }
            return j;
        }
    }

    void Core::routeMesh(const HttpRequest &req, HttpResponse &res, const User &user, const std::vector<std::string> &parts) {
        const std::string &m = req.method;
        const bool get = m == "GET" || m == "HEAD";
        const size_t n = parts.size();
        auto at = [&](size_t i) { return i < n ? parts[i] : std::string(); };
        const bool admin = user.rank >= 50;
        // Serialize policy/version/remove mutations with the joined network installer.
        std::unique_lock<std::recursive_mutex> lifecycle(m_meshLifecycle, std::defer_lock);
        if (!get) lifecycle.lock();

        if (at(1) == "catalog") {
            if (get && n == 4 && at(3) == "metadata" && (get || m == "POST")) {
                if (get && n == 4 && at(3) == "metadata") {
                MeshRecord record;
                if (!m_mesh.record(at(2), record)) {
                    error(res, 404, "not in the catalog");
                    return;
                }
                json metadata;
                bool available = providerMetadataRead(at(2), metadata);
                bool metadataNeedsStore = false;
                std::string fetchError;
                const int64_t now = static_cast<int64_t>(std::time(nullptr));
                if (!available) {
                    ProviderMetadata::LookupResult lookup;
                    available = ProviderMetadata::lookup(
                        record.tags,
                        [this](const std::string &url, size_t maxBytes, std::string &bytes,
                               std::string &type, std::string &failure) {
                            return fetchUrl(url, maxBytes, bytes, type, failure);
                        },
                        lookup, &fetchError);
                    metadataNeedsStore = available;
                    const int64_t updated = available ? now : 0;
                    metadata = {
                        {"available", available},
                        {"imdb_rating", lookup.imdbRating},
                        {"imdb_votes", lookup.imdbVotes},
                        {"kinopoisk_rating", lookup.kinopoiskRating},
                        {"kinopoisk_votes", lookup.kinopoiskVotes},
                        {"original_title", lookup.originalTitle},
                        // Keep the source URL private to the server-side sidecar.
                        {"poster_url", lookup.posterUrl},
                        {"poster_fetch_attempted_at", int64_t(0)},
                        {"poster_fetched_at", int64_t(0)},
                        {"metadata_updated", updated}
                    };
                }

                if (available) {
                    const std::string posterUrl = metadata.value("poster_url", std::string());
                    if (ProviderMetadata::safePosterUrl(posterUrl)) {
                        std::string existingBytes, existingType, existingSource;
                        const bool existingCover = coverRead(at(2), existingBytes, existingType, existingSource);
                        // Provider metadata may accompany a user/torrent image. Never replace
                        // those; the automatically extracted probe frame is a replaceable fallback.
                        const bool replaceableCover = !existingCover ||
                            existingSource == "provider" || existingSource == "probe";
                        const int64_t lastAttempt = metadata.value("poster_fetch_attempted_at", int64_t(0));
                        const bool retryDue = lastAttempt <= 0 || now < lastAttempt ||
                                              now - lastAttempt >= 3600;
                        if (replaceableCover && retryDue) {
                            metadata["poster_fetch_attempted_at"] = now;
                            metadataNeedsStore = true;
                            std::string posterBytes, posterType, posterError;
                            if (coverFetchUrl(posterUrl, posterBytes, posterType, posterError)) {
                                std::string storeError;
                                if (coverStore(at(2), posterBytes, "provider", storeError)) {
                                    metadata["poster_fetched_at"] = now;
                                } else if (fetchError.empty()) {
                                    fetchError = storeError;
                                }
                            } else if (fetchError.empty()) {
                                fetchError = posterError;
                            }
                        }
                    } else if (metadata.value("poster_url", std::string()).empty()) {
                        // A provider can legitimately supply ratings without artwork.
                    }
                }

                // Ratings and titles are useful independently of artwork. Persist a
                // successful provider lookup even when a custom poster is protected,
                // or when the provider has no safe poster URL. Only a fresh lookup or
                // a due poster retry causes a disk write.
                if (available && metadataNeedsStore) {
                    std::string storeError;
                    if (!providerMetadataStore(at(2), metadata, storeError) && fetchError.empty())
                        fetchError = storeError;
                }

                std::string posterBytes, posterType, posterSource;
                const bool hasPoster = coverRead(at(2), posterBytes, posterType, posterSource);
                json response = {
                    {"available", available},
                    {"imdb_rating", metadata.value("imdb_rating", 0.0)},
                    {"imdb_votes", metadata.value("imdb_votes", int64_t(0))},
                    {"kinopoisk_rating", metadata.value("kinopoisk_rating", 0.0)},
                    {"kinopoisk_votes", metadata.value("kinopoisk_votes", int64_t(0))},
                    {"metadata_updated", metadata.value("metadata_updated", int64_t(0))}
                };
                const int64_t version = metadata.value("poster_fetched_at",
                    metadata.value("metadata_updated", int64_t(0)));
                if (!metadata.value("original_title", std::string()).empty())
                    response["original_title"] = metadata["original_title"];
                if (hasPoster) {
                    response["poster_path"] = "/api/v1/catalog/" + at(2) +
                                              "/metadata/poster";
                    response["poster_version"] = std::to_string(version) + "-" +
                                                 std::to_string(posterBytes.size());
                }
                if (!fetchError.empty())
                    response["error"] = "Provider metadata or poster is temporarily unavailable";
                res.send(200, "application/json; charset=utf-8", response.dump(),
                         {{"Cache-Control", "private, max-age=0"}, {"Vary", "Authorization, Cookie"}});
                return;
                }
            }
            if (m == "POST" && n == 4 && at(3) == "metadata") {
                MeshRecord record;
                if (!m_mesh.record(at(2), record)) {
                    error(res, 404, "not in the catalog");
                    return;
                }
                providerMetadataForget(at(2));
                res.send(202, "application/json; charset=utf-8",
                         json{{"status", "refreshing"}, {"hash", at(2)}}.dump(),
                         {{"Cache-Control", "no-store"}});
                return;
            }
            if (get && n == 5 && at(3) == "metadata" && at(4) == "poster") {
                MeshRecord record;
                if (!m_mesh.record(at(2), record)) {
                    error(res, 404, "not in the catalog");
                    return;
                }
                std::string bytes, type, source;
                if (!coverRead(at(2), bytes, type, source)) {
                    error(res, 404, "provider poster is not cached");
                    return;
                }
                const std::string etag = "\"" + at(2) + "-" + std::to_string(bytes.size()) + "\"";
                const std::map<std::string, std::string> headers = {
                    {"ETag", etag}, {"Cache-Control", "private, max-age=86400"},
                    {"X-Content-Type-Options", "nosniff"}, {"X-P2Play-Cover", source},
                    {"Vary", "Authorization, Cookie"}
                };
                if (req.header("if-none-match") == etag) res.send(304, type, "", headers);
                else res.send(200, type, bytes, headers);
                return;
            }
            if (get && n == 4 && (at(3) == "description" || at(3) == "poster")) {
                MeshRecord record;
                if (!m_mesh.record(at(2), record)) { error(res, 404, "not in the catalog"); return; }
                const auto selectedList = req.param("list");
                if (!selectedList.empty() && !record.lists.count(selectedList)) { error(res, 404, "record not in list"); return; }
                std::string bytes, type, err = "media not found";
                for (const auto &pk : record.lists) {
                    if (!selectedList.empty() && pk != selectedList) continue;
                    err = m_mesh.media(pk, at(2), at(3), bytes, type);
                    if (err.empty()) break;
                    if (err == "media unavailable" || err == "media pack hash mismatch")
                        meshMediaRequest(pk, at(2), at(3));
                }
                if (!err.empty()) {
                    const bool missing = err == "media not found" || err == "record not found";
                    if (!missing) {
                        res.send(503, "application/json", json{{"error", err}, {"retry", true}}.dump(), {{"Retry-After", "2"}, {"X-Content-Type-Options", "nosniff"}});
                    } else error(res, 404, err);
                    return;
                }
                const std::map<std::string, std::string> headers = {{"X-Content-Type-Options", "nosniff"}, {"Cache-Control", "private, max-age=300"}};
                if (m == "HEAD") res.begin(200, type, bytes.size(), headers);
                else res.send(200, type, bytes, headers);
                return;
            }
            if (get && n == 3 && at(2) == "tags") {
                res.json(200, json{{"tags", m_mesh.tags()}}.dump());
            } else if (get && n == 3 && at(2) == "search") {
                int limit = std::atoi(req.param("limit").c_str());
                limit = limit <= 0 ? 50 : std::min(limit, 500);

                // Optional catalog scope. "lists" is a comma-separated set of list public keys;
                // keep "list" as a convenient single-key alias.
                const std::string requestedLists = req.param("lists").empty()
                                                       ? req.param("list") : req.param("lists");
                std::set<std::string> listFilter;
                std::stringstream listStream(requestedLists);
                std::string listKey;
                while (std::getline(listStream, listKey, ',')) {
                    if (listKey.size() != 64 ||
                        !std::all_of(listKey.begin(), listKey.end(), [](unsigned char c) {
                            return std::isxdigit(c) != 0;
                        })) {
                        continue;
                    }
                    std::transform(listKey.begin(), listKey.end(), listKey.begin(),
                                   [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
                    listFilter.insert(std::move(listKey));
                }

                json cacheLists = json::array();
                for (const auto &key : listFilter) cacheLists.push_back(key);
                const std::string cacheKey = json{
                    {"query", req.param("q")}, {"tag", req.param("tag")},
                    // Keep the caller's original selection distinct from the resolved
                    // filter: an invalid non-empty selection must never share the
                    // all-lists cache entry just because it resolves to an empty set.
                    {"requested_lists", requestedLists}, {"lists", cacheLists},
                    {"limit", limit}, {"revision", m_mesh.searchRevision()}
                }.dump();
                const std::string cacheDirectory = m_store.dir() + "/catalog-search";
                const int64_t now = static_cast<int64_t>(std::time(nullptr));
                const int64_t ttl = static_cast<int64_t>(m_settings.cacheTtlDays) * 24 * 60 * 60;
                json results;
                const bool cacheHit = CatalogSearchCache::load(cacheDirectory, cacheKey, now, ttl, results);
                if (!cacheHit) {
                    results = json::array();
                    if (requestedLists.empty() || !listFilter.empty()) {
                        for (const MeshRecord &r : m_mesh.search(req.param("q"), req.param("tag"),
                                                                  static_cast<size_t>(limit), listFilter)) {
                            results.push_back(r.json());
                        }
                    }
                    CatalogSearchCache::store(cacheDirectory, cacheKey, now, results);
                }
                // Expiry sweep runs at most once per hour; hits only touch file mtimes and
                // never create an in-memory cache of search results.
                static std::mutex cleanupMutex;
                static std::chrono::steady_clock::time_point lastCleanup;
                {
                    std::lock_guard<std::mutex> lock(cleanupMutex);
                    const auto steadyNow = std::chrono::steady_clock::now();
                    if (lastCleanup.time_since_epoch().count() == 0 ||
                        steadyNow - lastCleanup >= std::chrono::hours(1)) {
                        lastCleanup = steadyNow;
                        CatalogSearchCache::cleanup(cacheDirectory, now, ttl);
                    }
                }
                res.json(200, json{{"results", results}}.dump());
            } else if (get && n == 3) {
                MeshRecord r;
                if (!m_mesh.record(at(2), r)) {
                    error(res, 404, "not in the catalog");
                    return;
                }
                json lists = json::array();
                for (const std::string &pk : r.lists) {
                    MeshList l;
                    if (m_mesh.list(pk, l)) {
                        lists.push_back(card(l));
                    }
                }
                json j = r.json();
                j["sources"] = lists;
                res.json(200, j.dump());
            } else {
                error(res, 404, "not found");
            }
            return;
        }

        if (at(1) == "lists") {
            if (get && n == 4 && at(3) == "status") {
                MeshList l;
                json j = m_mesh.list(at(2), l) ? card(l) : json{{"pubkey", at(2)}};
                j["net"] = meshState(at(2));
                res.json(200, j.dump());
                return;
            }
            if (n == 4 && (at(3) == "files" || at(3) == "policy")) {
                MeshList l;
                if (!m_mesh.list(at(2), l)) {
                    if (m != "POST" || at(3) != "policy") { error(res, 404, "list not found"); return; }
                    l.pubkey = at(2);
                }
                if (get) {
                    json files = json::array();
                    for (const auto &f : m_mesh.plan(l.pubkey)) files.push_back({{"path", f.path}, {"sha256", f.sha256}, {"bytes", f.bytes}, {"records", f.records}, {"shard", f.shard}, {"kind", f.kind}, {"selected", f.selected}, {"present", f.present}});
                    res.json(200, json{{"policy", m_mesh.policy(l.pubkey).json()}, {"files", files}}.dump()); return;
                }
                if (!admin) { error(res, 403, "insufficient permissions"); return; }
                auto b = json::parse(req.body, nullptr, false);
                if (m != "POST" || !b.is_object()) { error(res, 400, "invalid request format"); return; }
                std::string err;
                if (at(3) == "files") {
                    if (!b.value("path", json()).is_string() || !b.value("source", json()).is_string()) { error(res, 400, "path and source are required"); return; }
                    err = m_mesh.installFile(l.pubkey, b["path"].get<std::string>(), b["source"].get<std::string>());
                } else {
                    auto p = m_mesh.policy(l.pubkey);
                    if (b.contains("shards")) {
                        if (!b["shards"].is_array() || b["shards"].size() > Mesh::kMaxSegments) { error(res, 400, "invalid shards"); return; }
                        p.shards.clear();
                        for (const auto &v : b["shards"]) { if (!v.is_string()) { error(res, 400, "invalid shard"); return; } p.shards.insert(v.get<std::string>()); }
                    }
                    struct BudgetField { const char *name; int64_t *value; };
                    const BudgetField budgetFields[] = {
                        {"record_bytes", &p.recordBytes},
                        {"media_bytes", &p.mediaBytes},
                        {"cache_bytes", &p.cacheBytes},
                    };
                    for (const auto &item : budgetFields) {
                        if (!b.contains(item.name)) continue;
                        const auto &v = b[item.name];
                        if (!v.is_number_integer() || (v.is_number_unsigned() && v.get<uint64_t>() > static_cast<uint64_t>(INT64_MAX))) { error(res, 400, "invalid budget"); return; }
                        *item.value = v.get<int64_t>();
                    }
                    if (b.contains("mirror_media")) {
                        if (!b["mirror_media"].is_boolean()) { error(res, 400, "invalid mirror_media"); return; }
                        p.mirrorMedia = b["mirror_media"].get<bool>();
                    }
                    err = m_mesh.setPolicy(l.pubkey, p);
                }
                if (!err.empty()) { error(res, 400, err); return; }
                if (at(3) == "policy") meshRefresh(l.pubkey);
                res.json(200, json{{"status", "updated"}}.dump()); return;
            }
            if (get && n == 2) {
                json lists = json::array();
                for (const MeshList &l : m_mesh.lists()) {
                    json j = card(l);
                    j["net"] = meshState(l.pubkey);
                    lists.push_back(j);
                }
                res.json(200, json{{"lists", lists}}.dump());
            } else if (get && n == 3 && at(2) == "discover") {
                // the lists the directory swarm told of, the most held first
                res.json(200, json{{"lists", meshDirectoryJson()}}.dump());
            } else if (m == "POST" && n == 3 && at(2) == "import") {
                if (!admin) {
                    error(res, 403, "insufficient permissions");
                    return;
                }
                json b = json::parse(req.body, nullptr, false);
                const std::string dir = b.is_object() && b.value("dir", json()).is_string() ? b["dir"].get<std::string>() : "";
                const std::string err = dir.empty() ? "dir is required" : m_mesh.accept(dir);
                if (!err.empty()) {
                    error(res, 400, err);
                    return;
                }
                meshSyncMetaSubscriptions();
                res.json(200, json{{"status", "imported"}}.dump());
            } else if (m == "DELETE" && n == 3) {
                if (!admin) {
                    error(res, 403, "insufficient permissions");
                    return;
                }
                const std::string err = m_mesh.remove(at(2));
                if (!err.empty()) {
                    error(res, err == "list not found" ? 404 : 400, err);
                    return;
                }
                meshForget(at(2));
                meshSyncMetaSubscriptions();
                res.json(200, json{{"status", "removed"}}.dump());
            } else if (m == "POST" && n == 4 && at(3) == "unsubscribe") {
                if (!admin) { error(res, 403, "insufficient permissions"); return; }
                const std::string err = m_mesh.remove(at(2));
                if (!err.empty()) {
                    error(res, err == "list not found" ? 404 : 400, err);
                    return;
                }
                meshForget(at(2));
                meshSyncMetaSubscriptions();
                res.json(200, json{{"status", "removed"}}.dump());
            } else if (m == "POST" && n == 3) {
                if (!admin) { error(res, 403, "insufficient permissions"); return; }
                // subscribe: the pointer from the DHT; "peers" (ip:port) help find the version
                json b = json::parse(req.body.empty() ? "{}" : req.body, nullptr, false);
                std::vector<std::string> peers;
                if (b.is_object() && b.value("peers", json()).is_array()) {
                    for (const auto &p : b["peers"]) {
                        if (p.is_string()) peers.push_back(p.get<std::string>());
                    }
                }
                const std::string err = meshSubscribe(at(2), peers);
                if (!err.empty()) {
                    error(res, 400, err);
                    return;
                }
                res.json(202, json{{"status", "subscribing"}}.dump());
            } else {
                error(res, 404, "not found");
            }
            return;
        }

        // publishing
        if (!admin) {
            error(res, 403, "insufficient permissions");
            return;
        }
        if (m == "POST" && n == 2) {
            json b = json::parse(req.body, nullptr, false);
            if (!b.is_object() || !b.value("name", json()).is_string()) {
                error(res, 400, "invalid request format");
                return;
            }
            std::string pubkey;
            const std::string desc = b.value("description", json()).is_string() ? b["description"].get<std::string>() : "";
            const auto type = b.value("type", json("catalog"));
            if (!type.is_string() || (type != "catalog" && type != "meta")) {
                error(res, 400, "type must be catalog or meta");
                return;
            }
            const std::string err = m_mesh.create(b["name"].get<std::string>(), desc, pubkey, type == "meta");
            if (!err.empty()) {
                error(res, 400, err);
                return;
            }
            res.json(201, json{{"pubkey", pubkey}}.dump());
            return;
        }
        MeshList l;
        if (m == "POST" && n == 4 && at(3) == "meta") {
            if (!m_mesh.list(at(2), l) || !l.own || !l.meta) {
                error(res, 404, "not an owned meta-list");
                return;
            }
            auto b = json::parse(req.body, nullptr, false);
            if (!b.is_object() || !b.value("items", json()).is_array()) {
                error(res, 400, "items array is required");
                return;
            }
            if (b["items"].size() > Mesh::kMaxMetaItems) {
                error(res, 400, "too many meta-list items");
                return;
            }
            std::vector<MeshMetaItem> items;
            for (const auto &item : b["items"]) {
                if (!item.is_object() || !item.value("pubkey", json()).is_string() ||
                    !item.value("annotation", json()).is_string() || !item.value("enabled", json()).is_boolean()) {
                    error(res, 400, "each item requires pubkey, annotation and enabled");
                    return;
                }
                items.push_back({item["pubkey"].get<std::string>(), item["annotation"].get<std::string>(),
                                 item["enabled"].get<bool>()});
            }
            const auto err = m_mesh.setMetaItems(l.pubkey, items);
            if (!err.empty()) {
                error(res, 400, err);
                return;
            }
            res.json(200, json{{"status", "pending"}, {"items", items.size()}}.dump());
            return;
        }
        if (m == "POST" && n == 5 && at(3) == "media") {
            if (!m_mesh.list(at(2), l) || !l.own) { error(res, 404, "not a list of this node"); return; }
            auto type = req.header("content-type");
            if (type.empty() && at(4) == "description") type = "text/plain; charset=utf-8";
            MeshMediaRef ref;
            auto err = m_mesh.addMedia(l.pubkey, at(4), type, req.body, ref);
            if (!err.empty()) { error(res, 400, err); return; }
            res.json(201, ref.json().dump()); return;
        }
        if (n != 4 || !m_mesh.list(at(2), l) || !l.own) {
            error(res, 404, "not a list of this node");
            return;
        }
        if (get && at(3) == "status") {
            json j = card(l);
            j["pending"] = m_mesh.pending(l.pubkey);
            j["pending_meta"] = m_mesh.hasPendingMeta(l.pubkey);
            res.json(200, j.dump());
        } else if (m == "POST" && at(3) == "records") {
            std::string err;
            int count = m_mesh.addPending(l.pubkey, req.body, err);
            if (count < 0) {
                error(res, 400, err);
                return;
            }
            res.json(200, json{{"count", count}, {"pending", m_mesh.pending(l.pubkey)}}.dump());
        } else if (m == "POST" && at(3) == "replace") {
            int64_t seq = 0;
            int inputRecords = 0;
            const std::string err = m_mesh.replace(l.pubkey, req.body, seq, inputRecords);
            if (!err.empty()) { error(res, 400, err); return; }
            meshReleased(l.pubkey);
            m_mesh.list(l.pubkey, l);
            json j = card(l);
            j["input_records"] = inputRecords;
            j["net"] = meshState(l.pubkey);
            res.json(200, j.dump());
        } else if (m == "POST" && (at(3) == "release" || at(3) == "snapshot")) {
            int64_t seq = 0;
            const std::string err = at(3) == "snapshot" ? m_mesh.compact(l.pubkey, seq) : m_mesh.release(l.pubkey, seq);
            if (!err.empty()) {
                error(res, 400, err);
                return;
            }
            meshReleased(l.pubkey);
            m_mesh.list(l.pubkey, l);
            json j = card(l);
            j["net"] = meshState(l.pubkey);
            res.json(200, j.dump());
        } else {
            error(res, 404, "not found");
        }
    }

}
