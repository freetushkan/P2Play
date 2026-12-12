// P2Play's native, versioned library API.
#include "core_torrent.hpp"
#include "preview_lease_cache.hpp"
#include "torrent_tags.hpp"
#include "torrent_marks.hpp"
#include "mesh_identifier_tag.hpp"
#include "provider_metadata.hpp"

#include <algorithm>
#include <cctype>
#include <cstdlib>
#include <cmath>
#include <ctime>
#include <fstream>
#include <iterator>
#include <limits>
#include <libtorrent/peer_info.hpp>
#include <map>
#include <set>
#include <string>
#include <vector>
#include <chrono>
#include <libtorrent/version.hpp>

namespace p2p {
    using nlohmann::json;

    namespace {
        constexpr auto kNativeInfoTimeout = std::chrono::seconds(60);

        bool apiError(HttpResponse &res, int status, const std::string &message) {
            return res.json(status, json{{"error", message}}.dump());
        }

        bool apiOk(HttpResponse &res, int status, const json &value) {
            return res.json(status, value.dump());
        }

        json apiBody(const HttpRequest &req) {
            json value = json::parse(req.body, nullptr, false);
            return value.is_object() ? value : json();
        }

        std::string apiString(const json &value, const char *key) {
            auto it = value.find(key);
            return it != value.end() && it->is_string() ? it->get<std::string>() : std::string();
        }

        std::string apiTrim(std::string value) {
            const auto first = value.find_first_not_of(" \t\r\n");
            if (first == std::string::npos) return "";
            const auto last = value.find_last_not_of(" \t\r\n");
            return value.substr(first, last - first + 1);
        }

        bool apiUnsigned(const std::string &value, size_t &result) {
            if (value.empty() || value.size() > 18 ||
                !std::all_of(value.begin(), value.end(), [](unsigned char c) { return c >= '0' && c <= '9'; })) {
                return false;
            }
            try {
                const unsigned long long parsed = std::stoull(value);
                if (parsed > static_cast<unsigned long long>(std::numeric_limits<size_t>::max())) return false;
                result = static_cast<size_t>(parsed);
                return true;
            } catch (...) {
                return false;
            }
        }

        bool apiSafeText(const std::string &value, size_t limit) {
            return value.size() <= limit &&
                   std::none_of(value.begin(), value.end(), [](unsigned char c) { return c < 0x20 || c == 0x7f; });
        }

        std::vector<std::string> apiWords(const std::string &folded) {
            std::vector<std::string> result;
            std::string word;
            for (unsigned char c : folded) {
                if (c < 0x80 && !std::isalnum(c)) {
                    if (!word.empty()) {
                        result.push_back(word);
                        word.clear();
                    }
                } else {
                    word += static_cast<char>(c);
                }
            }
            if (!word.empty()) result.push_back(word);
            return result;
        }
    }

    bool Core::routeP2PlayV1(const HttpRequest &req, HttpResponse &res, const User &user,
                             const std::vector<std::string> &parts) {
        const std::string &method = req.method;
        const bool get = method == "GET" || method == "HEAD";
        const size_t count = parts.size();
        auto at = [&](size_t index) { return index < count ? parts[index] : std::string(); };

        if (get && count == 4 && at(2) == "auth" && at(3) == "me")
            return apiOk(res, 200, user.json(false));

        // This is a product-owned response schema, not a legacy compatibility/external host status payload.
        auto item = [&](const TorrentPtr &torrent) {
            TorrentRecord record;
            int64_t addedAt = 0;
            {
                std::lock_guard<std::mutex> lock(m_mutex);
                record = torrent->rec;
                auto it = record.users.find(user.id);
                if (it != record.users.end()) addedAt = it->second;
            }
            const json state = status(torrent);
            // the server's own picture of the torrent, when the client sent none: the bytes are
            // served by GET /api/v1/torrents/{hash}/cover, never inlined in a library listing
            std::string coverSource;
            const bool hasCover = record.poster.empty() && coverInfo(record.hash, coverSource);
            return json{
                {"hash", record.hash},
                {"title", record.title},
                {"original_title", record.originalTitle},
                {"poster", record.poster},
                {"imdb_rating", record.imdbRating},
                {"imdb_votes", record.imdbVotes},
                {"kinopoisk_rating", record.kinopoiskRating},
                {"kinopoisk_votes", record.kinopoiskVotes},
                {"metadata_updated", record.metadataUpdated},
                {"cover", hasCover},
                {"cover_source", hasCover ? coverSource : std::string()},
                {"marks", record.marks},
                {"category", TorrentMarks::join(record.marks)},
                {"tags", record.tags},
                {"size", record.size},
                {"timestamp", record.timestamp},
                {"added_at", addedAt},
                {"state", state.value("stat", 0)},
                {"state_text", state.value("stat_string", std::string())},
                {"file_count", record.files.size()},
                {"download_speed", state.value("download_speed", 0.0)},
                {"upload_speed", state.value("upload_speed", 0.0)}
            };
        };

        // Resolve title-only IMDb suggestions for manual add. The caller chooses a
        // candidate; we never silently attach the first fuzzy title match.
        if (count == 4 && at(2) == "metadata" && at(3) == "suggest" && method == "POST") {
            const json body = apiBody(req);
            const std::string title = apiTrim(apiString(body, "title"));
            if (!apiSafeText(title, 160) || title.size() < 2)
                return apiError(res, 400, "an original title of 2 to 160 characters is required");
            std::string bytes, type, fetchError;
            const std::string url = ProviderMetadata::Endpoints::kImdbSuggestionBase + HttpServer::urlEncode(title) + ".json";
            if (!fetchUrl(url, 1024u * 1024u, bytes, type, fetchError))
                return apiError(res, 502, fetchError.empty() ? "IMDb suggestion lookup failed" : fetchError);
            json results;
            if (!ProviderMetadata::parseSuggestionCandidates(bytes, results))
                return apiError(res, 502, "IMDb suggestion service returned an invalid response");
            return apiOk(res, 200, {{"results", results}});
        }

        // GET /api/v1/library/marks (with the old categories route retained as an API alias)
        if (get && count == 4 && at(2) == "library" &&
            (at(3) == "marks" || at(3) == "categories")) {
            std::map<std::string, std::string> marks;
            for (const TorrentPtr &torrent : listOf(user.id, false)) {
                std::vector<std::string> torrentMarks;
                {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    torrentMarks = torrent->rec.marks;
                }
                for (const std::string &mark : torrentMarks) {
                    if (!mark.empty()) marks.emplace(meshFold(mark), mark);
                }
            }
            json values = json::array();
            for (const auto &mark : marks) values.push_back(mark.second);
            return apiOk(res, 200, {{"marks", values}, {"categories", values}});
        }

        // GET /api/v1/library/torrents
        // Search, mark filtering and sorting happen over the complete library before paging.
        if (get && count == 4 && at(2) == "library" && at(3) == "torrents") {
            struct Entry {
                TorrentPtr torrent;
                TorrentRecord record;
                int64_t addedAt = 0;
            };
            std::vector<Entry> all;
            std::map<std::string, std::string> marksMap;
            for (const TorrentPtr &torrent : listOf(user.id, false)) {
                Entry entry;
                entry.torrent = torrent;
                {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    entry.record = torrent->rec;
                    auto added = entry.record.users.find(user.id);
                    if (added != entry.record.users.end()) entry.addedAt = added->second;
                }
                for (const std::string &mark : entry.record.marks) {
                    if (!mark.empty()) marksMap.emplace(meshFold(mark), mark);
                }
                all.push_back(std::move(entry));
            }

            json marks = json::array();
            for (const auto &mark : marksMap) marks.push_back(mark.second);

            const std::vector<std::string> terms = apiWords(meshFold(req.param("q")));
            const std::string markFilter = meshFold(apiTrim(req.param("mark").empty() ? req.param("category") : req.param("mark")));
            std::vector<Entry> filtered;
            filtered.reserve(all.size());
            for (Entry &entry : all) {
                const std::string title = meshFold(entry.record.title);
                const std::string hash = meshFold(entry.record.hash);
                const std::string marksText = meshFold(TorrentMarks::join(entry.record.marks));
                if (!markFilter.empty()) {
                    if (markFilter == "none") {
                        if (!entry.record.marks.empty()) continue;
                    } else {
                        const bool hasSelectedMark = std::any_of(
                            entry.record.marks.begin(), entry.record.marks.end(),
                            [&](const std::string &mark) { return meshFold(mark) == markFilter; });
                        if (!hasSelectedMark) continue;
                    }
                }
                const std::string haystack = title + " " + hash + " " + marksText;
                bool matches = true;
                for (const std::string &term : terms) {
                    if (haystack.find(term) == std::string::npos) {
                        matches = false;
                        break;
                    }
                }
                if (matches) filtered.push_back(std::move(entry));
            }

            const std::string sort = req.param("sort").empty() ? "date" : req.param("sort");
            if (sort != "date" && sort != "title" && sort != "size") {
                return apiError(res, 400, "sort must be date, title or size");
            }
            const std::string order = req.param("order").empty() ? (sort == "title" ? "asc" : "desc") : req.param("order");
            if (order != "asc" && order != "desc") {
                return apiError(res, 400, "order must be asc or desc");
            }
            const bool descending = order == "desc";
            std::stable_sort(filtered.begin(), filtered.end(), [&](const Entry &left, const Entry &right) {
                int comparison = 0;
                if (sort == "date") {
                    comparison = left.addedAt < right.addedAt ? -1 : left.addedAt > right.addedAt ? 1 : 0;
                } else if (sort == "size") {
                    comparison = left.record.size < right.record.size ? -1 : left.record.size > right.record.size ? 1 : 0;
                } else {
                    const std::string a = meshFold(left.record.title);
                    const std::string b = meshFold(right.record.title);
                    comparison = a < b ? -1 : a > b ? 1 : 0;
                }
                if (comparison == 0) return left.record.hash < right.record.hash;
                return descending ? comparison > 0 : comparison < 0;
            });

            size_t offset = 0, limit = filtered.size();
            if (req.has("offset") && !apiUnsigned(req.param("offset"), offset)) {
                return apiError(res, 400, "offset must be a non-negative integer");
            }
            if (req.has("limit")) {
                if (!apiUnsigned(req.param("limit"), limit) || limit == 0 || limit > 1000) {
                    return apiError(res, 400, "limit must be between 1 and 1000");
                }
            }

            json values = json::array();
            const size_t end = std::min(filtered.size(), offset > filtered.size() ? filtered.size() : offset + std::min(limit, filtered.size() - offset));
            for (size_t i = std::min(offset, filtered.size()); i < end; ++i) {
                values.push_back(item(filtered[i].torrent));
            }
            return apiOk(res, 200, {
                {"items", values},
                {"total", filtered.size()},
                {"total_all", all.size()},
                {"offset", offset},
                {"limit", limit},
                {"marks", marks},
                {"categories", marks}
            });
        }

        // POST /api/v1/torrents — JSON {link,title,marks,poster_url} or multipart
        // {file,title,marks,poster_url,poster_file}. The chosen image is stored on this node.
        if (count == 4 && at(2) == "torrents" && at(3) == "preview" && method == "POST") {
            const json body = json::parse(req.body, nullptr, false);
            if (!body.is_object()) return apiError(res, 400, "JSON object required");
            const std::string link = body.value("link", std::string());
            if (link.empty()) return apiError(res, 400, "link is required");
            std::vector<std::string> previewTags;
            if (body.contains("tags") && !TorrentTags::fromJson(body["tags"], previewTags, nullptr))
                return apiError(res, 400, "tags must be a valid array of category/provider tags");

            // A preview gets a scoped server reference while the request is in flight.
            // A short per-user grant lets the player open the selected result afterwards;
            // it expires server-side and never becomes a database owner.
            std::string error;
            TemporaryLease previewLease = addTemporary(link, error);
            TorrentPtr torrent = previewLease.get();
            if (!torrent) return apiError(res, 400, error);
            bool tagsMerged = true;
            bool queueCover = false;
            std::vector<std::string> previewMarks;
            if ((body.contains("marks") || body.contains("category")) &&
                !TorrentMarks::fromJson(body.contains("marks") ? body["marks"] : body["category"],
                                        previewMarks, &error)) {
                return apiError(res, 400, error);
            }
            const bool hasSupportedProviderId = std::any_of(previewTags.begin(), previewTags.end(),
                [](const std::string &tag) {
                    MeshIdentifierTag::Identifier identifier;
                    return MeshIdentifierTag::parseIdentifierTag(tag, &identifier) &&
                           (identifier.provider == "imdb" || identifier.provider == "kinopoisk");
                });
            {
                std::lock_guard<std::mutex> lock(m_mutex);
                const bool persistentRecord = !torrent->rec.users.empty();
                if (!persistentRecord) {
                    const std::string title = body.value("title", std::string());
                    const std::string poster = body.value("poster", std::string());
                    const std::string data = body.value("data", std::string());
                    if (torrent->rec.title.empty() && !title.empty()) torrent->rec.title = title;
                    if (torrent->rec.poster.empty() && !poster.empty()) torrent->rec.poster = poster;
                    if (torrent->rec.marks.empty() && !previewMarks.empty()) torrent->rec.marks = previewMarks;
                    if (torrent->rec.data.empty() && !data.empty()) torrent->rec.data = data;
                    if (!previewTags.empty()) tagsMerged = TorrentTags::merge(torrent->rec.tags, previewTags, &error);
                }
                if (tagsMerged) {
                    const auto now = std::chrono::steady_clock::now();
                    PreviewLeaseCache::grant(torrent->previewUsers, user.id, now);
                    torrent->lastUse = now;
                    // Provider lookups are useful in every mode when a supported ID is
                    // present. Content extraction for a preview still requires "all".
                    queueCover = !torrent->rec.users.empty() || hasSupportedProviderId ||
                                 m_settings.coverMode == CoverPolicy::Mode::All;
                }
            }
            if (!tagsMerged) return apiError(res, 400, error);
            if (queueCover) coverRequest(torrent->rec.hash);
            return apiOk(res, 200, {{"torrent", item(torrent)}, {"preview", true}});
        }
        if (count == 3 && at(2) == "torrents" && method == "POST") {
            std::string link, title, originalTitle, marks, poster, posterUrl, torrentFile, posterBytes, posterType, error;
            bool hasFile = false, hasPosterFile = false, hasTags = false, hasMarks = false;
            json marksValue, tagValue;
            std::vector<std::string> requestedTags;
            const std::string contentType = req.header("content-type");
            if (contentType.rfind("multipart/form-data", 0) == 0) {
                const auto fields = parseMultipart(req);
                auto field = [&](const char *name) {
                    auto it = fields.find(name);
                    return it == fields.end() ? std::string() : it->second.second;
                };
                link = apiTrim(field("link"));
                title = apiTrim(field("title"));
                originalTitle = apiTrim(field("original_title"));
                if (fields.count("marks")) {
                    marksValue = apiTrim(field("marks"));
                    hasMarks = true;
                } else if (fields.count("category")) {
                    marksValue = apiTrim(field("category"));
                    hasMarks = true;
                }
                poster = apiTrim(field("poster"));
                posterUrl = apiTrim(field("poster_url"));
                const auto rawTags = fields.find("tags");
                if (rawTags != fields.end()) {
                    tagValue = json::parse(rawTags->second.second, nullptr, false);
                    if (tagValue.is_discarded()) return apiError(res, 400, "tags must be a JSON array");
                    hasTags = true;
                }
                auto file = fields.find("file");
                if (file != fields.end()) {
                    if (file->second.first.empty()) return apiError(res, 400, "file part must include a filename");
                    hasFile = true;
                    torrentFile = file->second.second;
                }
                auto image = fields.find("poster_file");
                if (image != fields.end()) {
                    if (image->second.first.empty()) return apiError(res, 400, "poster_file part must include a filename");
                    hasPosterFile = true;
                    posterBytes = image->second.second;
                }
            } else {
                const json body = apiBody(req);
                if (body.is_null()) return apiError(res, 400, "a JSON object is expected");
                link = apiTrim(apiString(body, "link"));
                title = apiTrim(apiString(body, "title"));
                originalTitle = apiTrim(apiString(body, "original_title"));
                if (body.contains("marks")) {
                    marksValue = body["marks"];
                    hasMarks = true;
                } else if (body.contains("category")) {
                    marksValue = body["category"];
                    hasMarks = true;
                }
                poster = apiTrim(apiString(body, "poster"));
                posterUrl = apiTrim(apiString(body, "poster_url"));
                if (body.contains("tags")) {
                    tagValue = body["tags"];
                    hasTags = true;
                }
            }

            std::vector<std::string> requestedMarks;
            if (hasMarks && !TorrentMarks::fromJson(marksValue, requestedMarks, &error)) {
                return apiError(res, 400, error);
            }
            if (hasTags && !TorrentTags::fromJson(tagValue, requestedTags, &error)) {
                return apiError(res, 400, error);
            }
            // A catalog tag is a convenient default only when the user has not supplied marks.
            if (requestedMarks.empty() && hasTags) {
                const std::string category = TorrentTags::firstCategory(requestedTags);
                if (!category.empty() && !TorrentMarks::append(requestedMarks, category, &error))
                    return apiError(res, 400, error);
            }
            marks = TorrentMarks::join(requestedMarks);

            if (hasFile && !link.empty()) return apiError(res, 400, "provide either a torrent file or a link, not both");
            if (hasFile && torrentFile.empty()) return apiError(res, 400, "torrent file is empty");
            if (!hasFile && link.empty()) return apiError(res, 400, "a magnet/link or a .torrent file is required");
            if (hasFile && torrentFile.size() > (16u * 1024u * 1024u)) {
                return apiError(res, 413, "torrent file exceeds the 16 MiB upload limit");
            }
            if (hasPosterFile && posterBytes.size() > (2u * 1024u * 1024u)) {
                return apiError(res, 413, "poster image exceeds the 2 MiB upload limit");
            }
            if (!hasFile && (!apiSafeText(link, 16384) || link.find_first_of("\r\n") != std::string::npos)) {
                return apiError(res, 400, "link is invalid or too long");
            }
            if (!apiSafeText(title, 512) || !apiSafeText(originalTitle, 256) || !apiSafeText(marks, TorrentMarks::kMaxInputBytes + 128) ||
                !apiSafeText(poster, 2048) || !apiSafeText(posterUrl, 2048)) {
                return apiError(res, 400, "title, marks or poster is too long or contains control characters");
            }
            if ((!posterUrl.empty() && hasPosterFile) || (!poster.empty() && (!posterUrl.empty() || hasPosterFile))) {
                return apiError(res, 400, "choose one poster source: legacy poster, URL or uploaded image");
            }
            if (hasPosterFile && !coverValidate(posterBytes, posterType)) {
                return apiError(res, 400, "poster_file must be a JPEG, PNG, WebP or GIF image no larger than 2 MiB");
            }
            if (!posterUrl.empty() && !coverFetchUrl(posterUrl, posterBytes, posterType, error)) {
                return apiError(res, 400, error);
            }

            const bool hasCustomPoster = hasPosterFile || !posterUrl.empty();
            if (hasCustomPoster && user.rank < 50)
                return apiError(res, 403, "administrator rank is required to set a shared poster");
            const std::string posterSeed = hasCustomPoster ? "p2play-poster-pending" : poster;
            // The non-empty seed prevents the cover worker from inspecting the torrent while
            // this request stores the user's image.
            TorrentPtr torrent = hasFile
                ? addMetadata(torrentFile, title, posterSeed, marks, "", user.id, error)
                : add(link, title, posterSeed, marks, "", user.id, error);
            if (!torrent) return apiError(res, 400, error.empty() ? "torrent could not be added" : error);

            if (hasTags || !originalTitle.empty()) {
                {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    if (hasTags && !TorrentTags::merge(torrent->rec.tags, requestedTags, &error)) {
                        return apiError(res, 400, error);
                    }
                    if (!originalTitle.empty()) torrent->rec.originalTitle = originalTitle;
                }
                save(torrent);
            }
            if (hasTags || !originalTitle.empty()) metadataRequest(torrent->rec.hash);

            // A torrs:// card may carry a poster URL. Cache it on this node so the web UI
            // can render it under the same-origin CSP; a failed/unsafe poster fetch never
            // prevents adding the torrent itself.
            if (!hasCustomPoster && poster.empty() && link.rfind("torrs://", 0) == 0) {
                std::string source;
                { std::lock_guard<std::mutex> lock(m_mutex); source = torrent->rec.poster; }
                if (source.rfind("http://", 0) == 0 || source.rfind("https://", 0) == 0) {
                    std::string imageBytes, imageType, posterError;
                    if (coverFetchUrl(source, imageBytes, imageType, posterError) &&
                        coverStore(torrent->rec.hash, imageBytes, "torrs", posterError)) {
                        const std::string posterPath = m_config.httpPrefix + "/api/v1/torrents/" +
                                                       torrent->rec.hash + "/poster";
                        { std::lock_guard<std::mutex> lock(m_mutex); torrent->rec.poster = posterPath; }
                        save(torrent);
                    }
                }
            }

            if (hasCustomPoster) {
                const std::string hash = torrent->rec.hash;
                const std::string posterPath = m_config.httpPrefix + "/api/v1/torrents/" + hash + "/poster";
                // Mark the user poster before touching the cover cache. If this infohash
                // already has an extraction job in flight, its final write will now skip it.
                { std::lock_guard<std::mutex> lock(m_mutex); torrent->rec.poster = posterPath; }
                save(torrent);
                coverForget(hash);
                if (!coverStore(hash, posterBytes, "client", error)) {
                    { std::lock_guard<std::mutex> lock(m_mutex); torrent->rec.poster.clear(); }
                    save(torrent);
                    coverRequest(hash);
                    return apiError(res, 400, error);
                }
            }

            log("[Web] native library add by %s: %s (%s)", user.name.c_str(), torrent->rec.hash.c_str(),
                hasFile ? "torrent file" : "link");
            return apiOk(res, 201, {{"torrent", item(torrent)}});
        }

        // GET/PUT /api/v1/preferences — persistent UI preferences per account.
        if (count == 3 && at(2) == "preferences") {
            if (get) return apiOk(res, 200, {{"preferences", m_auth.preferences(user.id)}});
            if (method != "PUT" && method != "PATCH") return apiError(res, 405, "method not allowed");
            const json body = apiBody(req);
            const json values = body.is_object() && body.contains("preferences") ? body["preferences"] : body;
            const std::string error = m_auth.setPreferences(user.id, values);
            if (!error.empty()) return apiError(res, 400, error);
            return apiOk(res, 200, {{"preferences", m_auth.preferences(user.id)}});
        }

        // GET /api/v1/history — per-user viewing history, newest activity first.
        if (get && count == 3 && at(2) == "history") {
            size_t since = 0;
            if (req.has("since") && !apiUnsigned(req.param("since"), since)) {
                return apiError(res, 400, "since must be a non-negative Unix timestamp");
            }
            return apiOk(res, 200, {{"history", libraryHistory(user.id, static_cast<int64_t>(since))}});
        }

        // Import/export portable .torrs library lists.
        if (count == 4 && at(2) == "library" && at(3) == "export" && get) {
            std::string contents;
            for (const TorrentPtr &torrent : listOf(user.id, false)) {
                const std::string line = torrsOf(torrent);
                if (!line.empty()) contents += line + "\n";
            }
            return res.send(200, "text/plain; charset=utf-8", contents,
                            {{"Content-Disposition", "attachment; filename=\"p2play-library.torrs\""}});
        }
        if (count == 4 && at(2) == "library" && at(3) == "import" && method == "POST") {
            std::string contents = req.body;
            if (req.header("content-type").rfind("multipart/form-data", 0) == 0) {
                const auto fields = parseMultipart(req);
                auto it = fields.find("file");
                contents = it == fields.end() ? std::string() : it->second.second;
            }
            if (contents.empty() || contents.size() > 16u * 1024u * 1024u) {
                return apiError(res, contents.empty() ? 400 : 413,
                                contents.empty() ? "a non-empty torrs library is required" : "library import exceeds 16 MiB");
            }
            int added = 0, skipped = 0, rejected = 0;
            size_t pos = 0;
            while (pos < contents.size()) {
                const size_t end = contents.find('\n', pos);
                const std::string line = apiTrim(contents.substr(pos, end == std::string::npos ? std::string::npos : end - pos));
                pos = end == std::string::npos ? contents.size() : end + 1;
                if (line.empty() || line[0] == '#') continue;
                const std::string link = line.rfind("torrs://", 0) == 0 ? line : "torrs://" + line;
                const std::string hash = hashOfLink(link);
                TorrentPtr known = hash.empty() ? nullptr : find(hash);
                if (known && owns(known, user.id)) { ++skipped; continue; }
                if (addCard(line, user.id)) ++added;
                else ++rejected;
            }
            log("[Web] native library import by %s: added=%d skipped=%d rejected=%d",
                user.name.c_str(), added, skipped, rejected);
            return apiOk(res, 200, {{"status", "imported"}, {"added", added},
                                    {"skipped", skipped}, {"rejected", rejected}});
        }

        // User management shares the core account store and permission checks with external host.
        if (count >= 3 && (at(2) == "catalog" || at(2) == "lists" || at(2) == "publish")) {
            std::vector<std::string> routeParts = {"api", at(2)};
            routeParts.insert(routeParts.end(), parts.begin() + 3, parts.end());
            routeMesh(req, res, user, routeParts);
            return true;
        }
        if (count >= 3 && at(2) == "users") {
            std::vector<std::string> userParts = {"api", "users"};
            userParts.insert(userParts.end(), parts.begin() + 3, parts.end());
            apiUsers(req, res, user, userParts);
            return true;
        }

        // Owner-only engine settings. Values are whitelisted and persisted through Store.
        if (count == 3 && at(2) == "settings") {
            if (user.rank < 100) return apiError(res, 403, "owner access required");
            if (get) return apiOk(res, 200, {{"settings", settingsJson()}, {"restart_required", false}});
            if (method != "PUT" && method != "PATCH") return apiError(res, 405, "method not allowed");
            const json body = apiBody(req);
            const json values = body.value("settings", body);
            if (!values.is_object() || values.empty()) return apiError(res, 400, "a non-empty settings object is required");

            json next = settingsJson();
            bool restartRequired = false;
            static const std::set<std::string> booleanKeys = {
                "UseDisk", "DiskCacheEnabled", "CoverFiles", "CoverEmbedded", "CoverProbe", "DisableUpload", "DisableTCP",
                "DisableUTP", "DisableDHT", "DisableMeshDirectory", "DisableUPNP", "DisablePEX",
                "EnableLPD", "EnableIPv6", "LPDIPv6", "ForceEncrypt", "AllowPrivateDhtNodes"
            };
            static const std::set<std::string> integerKeys = {
                "CacheSize", "CacheTtlDays", "DiskCacheSize", "ReaderReadAHead", "PreloadCache", "TorrentDisconnectTimeout",
                "ConnectionsLimit", "DownloadRateLimit", "UploadRateLimit", "PeersListenPort"
            };
            static const std::set<std::string> stringKeys = {"TorrentsSavePath", "P2PDhtBootstrap", "CoverMode"};
            for (auto it = values.begin(); it != values.end(); ++it) {
                const std::string &key = it.key();
                // a value the caller repeats is not a change: the client may send the whole form
                const bool changed = !next.contains(key) || next[key] != it.value();
                if (booleanKeys.count(key)) {
                    if (!it.value().is_boolean()) return apiError(res, 400, key + " must be boolean");
                    next[key] = it.value();
                    if ((key == "UseDisk" || key == "EnableIPv6" || key == "DisableMeshDirectory" || key == "ForceEncrypt" ||
                         key == "AllowPrivateDhtNodes" || key == "DisablePEX") && changed) restartRequired = true;
                } else if (integerKeys.count(key)) {
                    if (!it.value().is_number_integer()) return apiError(res, 400, key + " must be an integer");
                    const int64_t value = it.value().get<int64_t>();
                    int64_t minimum = 0, maximum = 1000000000;
                    if (key == "CacheSize") { minimum = 16LL * 1024 * 1024; maximum = 8LL * 1024 * 1024 * 1024; }
                    else if (key == "CacheTtlDays") { minimum = 1; maximum = 3650; }
                    else if (key == "DiskCacheSize") { minimum = 256LL * 1024 * 1024; maximum = 2LL * 1024 * 1024 * 1024 * 1024; }
                    else if (key == "ReaderReadAHead") { minimum = 5; maximum = 100; }
                    else if (key == "PreloadCache") { minimum = 0; maximum = 100; }
                    else if (key == "TorrentDisconnectTimeout") { minimum = 5; maximum = 86400; }
                    else if (key == "ConnectionsLimit") { minimum = 5; maximum = 1000; }
                    else if (key == "PeersListenPort") { minimum = 0; maximum = 65535; if (changed) restartRequired = true; }
                    if (value < minimum || value > maximum) return apiError(res, 400, key + " is outside the supported range");
                    next[key] = value;
                } else if (stringKeys.count(key)) {
                    if (!it.value().is_string()) return apiError(res, 400, key + " must be a string");
                    const std::string value = it.value().get<std::string>();
                    const size_t maximum = key == "TorrentsSavePath" ? 1024 : key == "CoverMode" ? 16 : 4096;
                    if (!apiSafeText(value, maximum)) return apiError(res, 400, key + " is too long or contains control characters");
                    if (key == "CoverMode") {
                        CoverPolicy::Mode mode;
                        if (!CoverPolicy::parse(value, &mode))
                            return apiError(res, 400, "CoverMode must be all, library or off");
                    }
                    next[key] = value;
                    if (changed && (key == "TorrentsSavePath" || key == "P2PDhtBootstrap")) restartRequired = true;
                } else if (key == "PublisherProxy") {
                    if (!it.value().is_object()) return apiError(res, 400, "PublisherProxy must be an object");
                    next[key] = it.value();
                } else {
                    return apiError(res, 400, "setting is read-only or unknown: " + key);
                }
            }
            if (next.value("UseDisk", false) && next.value("DiskCacheEnabled", false))
                return apiError(res, 400, "UseDisk and DiskCacheEnabled are mutually exclusive");
            try {
                m_store.setSettings(next);
                loadSettings();
                applySettings();
                restartRequired = restartRequired || m_store.publisherProxyNeedsRestart();
            } catch (const std::exception &error) {
                return apiError(res, 400, error.what());
            }
            log("[Web] native engine settings updated by %s", user.name.c_str());
            return apiOk(res, 200, {{"settings", settingsJson()}, {"restart_required", restartRequired}});
        }

        // GET /api/v1/system/log: owner-only, bounded tail of the host-owned active log.
        if (get && count == 4 && at(2) == "system" && at(3) == "log") {
            if (user.rank < 100) return apiError(res, 403, "owner access required");
            const std::string path = m_config.logPath.empty()
                ? (m_config.dataDir + "/p2play.log") : m_config.logPath;
            std::ifstream input(path, std::ios::binary);
            if (!input) return apiError(res, 404, "log file is not available");
            input.seekg(0, std::ios::end);
            const std::streamoff fileSize = input.tellg();
            if (fileSize < 0) return apiError(res, 500, "cannot determine log file size");
            constexpr std::streamoff maxBytes = 128 * 1024;
            const std::streamoff start = fileSize > maxBytes ? fileSize - maxBytes : 0;
            input.seekg(start, std::ios::beg);
            if (start > 0) {
                std::string discarded;
                std::getline(input, discarded);
            }
            std::string content((std::istreambuf_iterator<char>(input)), std::istreambuf_iterator<char>());
            if (content.size() > static_cast<size_t>(maxBytes)) {
                content.erase(0, content.size() - static_cast<size_t>(maxBytes));
            }
            return apiOk(res, 200, {
                {"path", path},
                {"content", content},
                {"bytes", content.size()},
                {"truncated", start > 0}
            });
        }

        // GET /api/v1/system/stats
        if (get && count == 4 && at(2) == "system" && at(3) == "stats") {
            int active = 0;
            {
                std::lock_guard<std::mutex> lock(m_mutex);
                for (const auto &entry : m_torrents) active += entry.second->active ? 1 : 0;
            }
            const auto uptime = std::chrono::duration_cast<std::chrono::seconds>(
                    std::chrono::steady_clock::now() - m_started).count();
            const auto cache = m_cache ? m_cache->stats() : RamCache::Stats{};
            return apiOk(res, 200, {
                {"stats", {{"active_sessions", active}, {"active_readers", activeStreams()},
                           {"cache_bytes", cache.bytes}, {"cache_capacity", cache.capacity},
                           {"cache_pieces", cache.pieces}, {"cache_evicted", cache.evicted},
                           {"disk_cache_enabled", m_settings.diskCacheEnabled},
                           {"disk_cache_bytes", diskCacheUsage()},
                           {"disk_cache_capacity", m_settings.diskCacheEnabled ? m_settings.diskCacheSize : 0}}},
                {"uptime_sec", uptime}, {"version", productVersion()},
                {"torrent", std::string("libtorrent ") + LIBTORRENT_VERSION}
            });
        }

        // GET/PUT/DELETE /api/v1/torrents/{infohash}
        if (at(2) == "torrents" && (count == 4 || (count == 5 && at(4) == "poster"))) {
            const std::string hash = meshFold(at(3));
            TorrentPtr torrent = find(hash);
            if (!torrent || !owns(torrent, user.id)) {
                return apiError(res, 404, "torrent not found in your library");
            }
            // The saved user poster is served by P2Play itself, using the same session.
            // Its file lives in the infohash cover store and outlives individual library entries until cache expiry.
            if (count == 5 && at(4) == "poster") {
                const std::string posterPath = m_config.httpPrefix + "/api/v1/torrents/" + hash + "/poster";
                if (get) {
                    std::string selected, bytes, type, source;
                    { std::lock_guard<std::mutex> lock(m_mutex); selected = torrent->rec.poster; }
                    if (selected != posterPath || !coverRead(hash, bytes, type, source)) {
                        return apiError(res, 404, "no user poster for this torrent");
                    }
                    const std::string etag = "\"" + hash + "-poster-" + std::to_string(bytes.size()) + "\"";
                    if (req.header("if-none-match") == etag) {
                        return res.send(304, type, "", {{"ETag", etag}, {"Cache-Control", "private, max-age=86400"}});
                    }
                    return res.send(200, type, bytes, {{"ETag", etag}, {"Cache-Control", "private, max-age=86400"},
                                                       {"X-P2Play-Poster", "client"}});
                }
                if (method == "POST") {
                    std::string bytes, type, url, error;
                    bool hasImage = false;
                    if (req.header("content-type").rfind("multipart/form-data", 0) == 0) {
                        const auto fields = parseMultipart(req);
                        auto image = fields.find("poster_file");
                        auto link = fields.find("poster_url");
                        if (image != fields.end()) {
                            if (image->second.first.empty()) return apiError(res, 400, "poster_file part must include a filename");
                            bytes = image->second.second;
                            hasImage = true;
                        }
                        if (link != fields.end()) url = apiTrim(link->second.second);
                    } else {
                        const json body = apiBody(req);
                        if (!body.is_object()) return apiError(res, 400, "a JSON object is expected");
                        url = apiTrim(apiString(body, "url"));
                    }
                    if (user.rank < 50) return apiError(res, 403, "administrator rank is required to set a shared poster");
                    if (hasImage && !url.empty()) return apiError(res, 400, "choose either a poster URL or an uploaded image");
                    if (hasImage && bytes.size() > (2u * 1024u * 1024u)) return apiError(res, 413, "poster image exceeds the 2 MiB upload limit");
                    if (hasImage && !coverValidate(bytes, type)) return apiError(res, 400, "poster must be a JPEG, PNG, WebP or GIF image");
                    if (!hasImage && url.empty()) return apiError(res, 400, "a poster URL or image file is required");
                    if (!hasImage && !coverFetchUrl(url, bytes, type, error)) return apiError(res, 400, error);
                    // Publish ownership first so an already queued automatic extractor can
                    // never overwrite the selected image while it is being persisted.
                    { std::lock_guard<std::mutex> lock(m_mutex); torrent->rec.poster = posterPath; }
                    save(torrent);
                    coverForget(hash);
                    if (!coverStore(hash, bytes, "client", error)) {
                        { std::lock_guard<std::mutex> lock(m_mutex); torrent->rec.poster.clear(); }
                        save(torrent);
                        coverRequest(hash);
                        return apiError(res, 400, error);
                    }
                    return apiOk(res, 200, {{"torrent", item(torrent)}});
                }
                if (method == "DELETE") {
                    if (user.rank < 50) return apiError(res, 403, "administrator rank is required to delete a shared poster");
                    // Clear either the explicitly selected poster or the automatic image
                    // cached for this infohash. Do not silently regenerate it: the operator
                    // can choose when to run the provider-first automatic lookup again.
                    { std::lock_guard<std::mutex> lock(m_mutex); torrent->rec.poster.clear(); }
                    save(torrent);
                    coverForget(hash);
                    return apiOk(res, 200, {{"status", "removed"}, {"hash", hash}});
                }
                return apiError(res, 405, "method not allowed");
            }

            if (get) {
                std::string selectedPoster;
                {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    selectedPoster = torrent->rec.poster;
                }
                std::string automaticCoverSource;
                const bool hasAutomaticCover = selectedPoster.empty() && coverInfo(hash, automaticCoverSource);
                const bool canDeletePoster = user.rank >= 50 && (!selectedPoster.empty() || hasAutomaticCover);
                return apiOk(res, 200, {{"torrent", item(torrent)}, {"details", torrentStatus(torrent, user.id)},
                                       {"can_delete_poster", canDeletePoster}});
            }

            if (method == "PUT") {
                const json body = apiBody(req);
                if (body.is_null()) return apiError(res, 400, "a JSON object is expected");
                const bool hasTitle = body.contains("title");
                const bool hasMarks = body.contains("marks") || body.contains("category");
                const bool hasPoster = body.contains("poster");
                const bool hasOriginalTitle = body.contains("original_title");
                const bool hasTags = body.contains("tags");
                if (!hasTitle && !hasMarks && !hasPoster && !hasOriginalTitle && !hasTags) {
                    return apiError(res, 400, "title, marks, poster, original_title or tags is required");
                }
                const char *marksField = body.contains("marks") ? "marks" : "category";
                if ((hasTitle && !body["title"].is_string()) ||
                    (hasPoster && !body["poster"].is_string()) ||
                    (hasOriginalTitle && !body["original_title"].is_string())) {
                    return apiError(res, 400, "title, poster and original_title must be strings");
                }
                const std::string title = hasTitle ? apiTrim(body["title"].get<std::string>()) : "";
                const std::string poster = hasPoster ? apiTrim(body["poster"].get<std::string>()) : "";
                const std::string originalTitle = hasOriginalTitle ? apiTrim(body["original_title"].get<std::string>()) : "";
                std::vector<std::string> requestedMarks;
                std::string marksError;
                if (hasMarks && !TorrentMarks::fromJson(body[marksField], requestedMarks, &marksError)) {
                    return apiError(res, 400, marksError);
                }
                if ((hasTitle && !apiSafeText(title, 512)) ||
                    (hasPoster && !apiSafeText(poster, 2048)) ||
                    (hasOriginalTitle && !apiSafeText(originalTitle, 256))) {
                    return apiError(res, 400, "torrent metadata is too long or contains control characters");
                }
                std::vector<std::string> requestedTags;
                std::string tagError;
                if (hasTags && !TorrentTags::fromJson(body["tags"], requestedTags, &tagError)) {
                    return apiError(res, 400, tagError);
                }
                auto providerIds = [](const std::vector<std::string> &tags) {
                    std::vector<std::string> identifiers;
                    for (const std::string &tag : tags) {
                        MeshIdentifierTag::Identifier identifier;
                        if (MeshIdentifierTag::parseIdentifierTag(tag, &identifier) &&
                            (identifier.provider == "imdb" || identifier.provider == "kinopoisk")) {
                            identifiers.push_back(identifier.provider + ":" + identifier.value);
                        }
                    }
                    std::sort(identifiers.begin(), identifiers.end());
                    identifiers.erase(std::unique(identifiers.begin(), identifiers.end()), identifiers.end());
                    return identifiers;
                };
                bool providerIdsChanged = false;
                bool refreshAutomaticCover = false;
                {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    if (hasTags) {
                        providerIdsChanged = providerIds(torrent->rec.tags) != providerIds(requestedTags);
                        torrent->rec.tags = requestedTags;
                    }
                    if (hasTitle) torrent->rec.title = title;
                    if (hasMarks) torrent->rec.marks = requestedMarks;
                    if (hasPoster) torrent->rec.poster = poster;
                    if (hasOriginalTitle) torrent->rec.originalTitle = originalTitle;
                    if (providerIdsChanged) {
                        torrent->rec.imdbRating = 0.0;
                        torrent->rec.imdbVotes = 0;
                        torrent->rec.kinopoiskRating = 0.0;
                        torrent->rec.kinopoiskVotes = 0;
                        torrent->rec.metadataUpdated = 0;
                        // Never clear or replace a user-selected poster when IDs change.
                        refreshAutomaticCover = torrent->rec.poster.empty();
                    }
                }
                save(torrent);
                // Re-resolve ratings and any provider poster after an IMDb/Kinopoisk ID
                // change. The server worker persists ratings only for library-owned torrents.
                if (providerIdsChanged) {
                    if (refreshAutomaticCover) coverForget(hash);
                    metadataRequest(hash);
                } else if (hasPoster && poster.empty()) {
                    // An emptied user poster frees the torrent for automatic cover lookup.
                    coverRequest(hash);
                }
                return apiOk(res, 200, {{"torrent", item(torrent)}});
            }

            if (method == "DELETE") {
                unlink(torrent, user.id);
                return apiOk(res, 200, {{"status", "removed"}, {"hash", hash}});
            }
            return apiError(res, 405, "method not allowed");
        }


        // Detailed torrent controls and file actions. File indexes are zero-based, matching
        // external host and the native v1 API. Store records retain the core's one-based file IDs.
        if (count >= 5 && at(2) == "torrents") {
            const std::string hash = meshFold(at(3));
            TorrentPtr torrent = find(hash);
            if (!torrent || !owns(torrent, user.id)) return apiError(res, 404, "torrent not found in your library");

            // A caller may cap the metadata wait with ?wait=<seconds> (0..120): a listing
            // request should answer \"not ready yet\" instead of holding the client for a minute.
            size_t waitSeconds = 0;
            const bool hasWait = req.has("wait");
            if (hasWait && (!apiUnsigned(req.param("wait"), waitSeconds) || waitSeconds > 120)) {
                return apiError(res, 400, "wait must be between 0 and 120 seconds");
            }
            TemporaryLease operationLease;
            auto ensureMetadata = [&](size_t defaultSeconds, bool requireActive = false) {
                // Stored file metadata is immutable for a torrent infohash. Read-only
                // library routes must not activate libtorrent again merely to return it.
                if (!owns(torrent, user.id)) {
                    apiError(res, 404, "torrent preview has expired");
                    return false;
                }
                bool filesCached = false;
                {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    filesCached = !torrent->rec.files.empty();
                }
                if (filesCached && !requireActive) return true;

                if (!operationLease) {
                    // Record the exact API route when it turns an idle torrent into a
                    // temporary libtorrent session. This makes recurring wakeups traceable.
                    log("[API] temporary torrent activation: %s %s (%s, cached_files=%d)",
                        req.method.c_str(), req.path.c_str(),
                        requireActive ? "active operation" : "file metadata unavailable",
                        filesCached ? 1 : 0);
                    std::string addError;
                    operationLease = addTemporary(hash, addError);
                    if (!operationLease) {
                        apiError(res, 503, addError.empty() ? "torrent could not be activated" : addError);
                        return false;
                    }
                }
                // Revalidate after acquiring the scoped reference: a volatile preview
                // grant may expire while this HTTP request is being dispatched.
                if (!owns(torrent, user.id)) {
                    apiError(res, 404, "torrent preview has expired");
                    return false;
                }
                const size_t seconds = hasWait ? waitSeconds : defaultSeconds;
                if (!waitInfo(torrent, std::chrono::seconds(seconds))) {
                    apiError(res, 504, seconds == 0 ? "torrent metadata is not ready yet"
                                                    : "torrent metadata is not ready yet (waited " +
                                                              std::to_string(seconds) + " s)");
                    return false;
                }
                return true;
            };
            auto fileAt = [&](int index, FileInfo &selected) {
                std::lock_guard<std::mutex> lock(m_mutex);
                for (const FileInfo &file : torrent->rec.files) {
                    if (file.index == index) { selected = file; return true; }
                }
                return false;
            };
            auto parseFileIndex = [&](const std::string &text, int &index) {
                size_t value = 0;
                if (!apiUnsigned(text, value) || value > 1000000) return false;
                index = static_cast<int>(value);
                return true;
            };

            auto fileMediaResponse = [&](int index, const FileInfo &selected,
                                         const json &media, bool hasCover) {
                // Web-UI fetches this same-origin URL with its authenticated cookie.
                // Native pPlay builds a tokenized URL from its own cached session.
                const std::string coverUrl = hasCover
                    ? "/api/v1/torrents/" + hash + "/files/" + std::to_string(index) + "/cover"
                    : std::string();
                std::string torrentPoster;
                {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    torrentPoster = torrent->rec.poster;
                }
                std::string torrentPosterKind;
                const std::string userPosterPath =
                    m_config.httpPrefix + "/api/v1/torrents/" + hash + "/poster";
                if (torrentPoster == userPosterPath) {
                    torrentPosterKind = "poster";
                } else if (torrentPoster.empty()) {
                    std::string source;
                    if (coverInfo(hash, source)) torrentPosterKind = "cover";
                }
                return apiOk(res, 200, {
                    {"hash", hash}, {"file_index", index}, {"file", selected.path},
                    {"media", media}, {"cover", hasCover}, {"cover_url", coverUrl},
                    {"can_set_poster", user.rank >= 50 && hasCover},
                    {"torrent_poster_kind", torrentPosterKind}
                });
            };
            auto validFolder = [](std::string value, std::string &folder) {
                value = apiTrim(value);
                while (!value.empty() && value.front() == '/') value.erase(value.begin());
                while (!value.empty() && value.back() == '/') value.pop_back();
                if (value.empty() || value.size() > 1024 || value.find('\\') != std::string::npos ||
                    value.find_first_of("\r\n") != std::string::npos) return false;
                size_t pos = 0;
                while (pos <= value.size()) {
                    size_t end = value.find('/', pos);
                    if (end == std::string::npos) end = value.size();
                    const std::string part = value.substr(pos, end - pos);
                    if (part.empty() || part == "." || part == "..") return false;
                    if (end == value.size()) break;
                    pos = end + 1;
                }
                folder = std::move(value);
                return true;
            };

            if (count == 5 && at(4) == "share" && method == "POST") {
                if (!ensureMetadata(15)) return true;
                std::vector<FileInfo> files;
                { std::lock_guard<std::mutex> lock(m_mutex); files = torrent->rec.files; }
                if (files.empty()) return apiError(res, 404, "torrent has no playable files");
                auto video = [](const std::string &path) {
                    const size_t dot = path.rfind('.');
                    if (dot == std::string::npos) return false;
                    std::string ext = path.substr(dot + 1);
                    std::transform(ext.begin(), ext.end(), ext.begin(), [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
                    return ext == "mkv" || ext == "mp4" || ext == "m4v" || ext == "avi" || ext == "mov" || ext == "ts" || ext == "webm" || ext == "mpg" || ext == "mpeg";
                };
                auto selected = std::find_if(files.begin(), files.end(),
                    [&](const FileInfo &f) { return f.index >= 0 && video(f.path); });
                if (selected == files.end()) {
                    selected = std::find_if(files.begin(), files.end(), [](const FileInfo &f) { return f.index >= 0; });
                }
                if (selected == files.end()) return apiError(res, 404, "torrent has no files with a native index");
                const int index = selected->index;
                const std::string path = m_config.httpPrefix + "/api/v1/torrents/" + hash + "/files/" + std::to_string(index) + "/stream?token=" + user.token;
                return res.send(200, "application/json; charset=utf-8", json{{"url", path}, {"file", selected->path}}.dump(),
                                {{"Cache-Control", "no-store"}, {"Referrer-Policy", "no-referrer"}});
            }
            if (count == 5 && at(4) == "files" && get) {
                // a file listing answers quickly by default; a player that wants the metadata
                // waits with ?wait=. A preview consumer can use this single response.
                if (!ensureMetadata(15)) return true; // ensureMetadata wrote the error response
                const json details = torrentStatus(torrent, user.id);
                std::string title;
                int64_t size = 0;
                {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    title = torrent->rec.title;
                    size = torrent->rec.size;
                }
                return apiOk(res, 200, {{"hash", hash}, {"title", title}, {"size", size},
                                        {"files", details.value("file_stats", json::array())},
                                        {"file_progress", details.value("file_progress", json::array())},
                                        {"viewed_files", details.value("viewed_files", json::array())}});
            }

            if (count == 5 && at(4) == "wake" && method == "POST") {
                if (!ensureMetadata(kNativeInfoTimeout.count(), true)) return true;
                return apiOk(res, 200, {{"status", "active"}, {"torrent", item(torrent)}});
            }

            if (count == 5 && at(4) == "viewed" && method == "PUT") {
                const json body = apiBody(req);
                if (!body.contains("viewed") || !body["viewed"].is_boolean()) {
                    return apiError(res, 400, "viewed must be a boolean");
                }
                std::vector<FileInfo> files;
                { std::lock_guard<std::mutex> lock(m_mutex); files = torrent->rec.files; }
                if (files.empty() && !ensureMetadata(15)) return true;
                { std::lock_guard<std::mutex> lock(m_mutex); files = torrent->rec.files; }
                const bool viewed = body["viewed"].get<bool>();
                const int64_t now = static_cast<int64_t>(time(nullptr));
                for (const FileInfo &file : files) {
                    ViewedRecord record = m_store.viewedFile(user.id, hash, file.legacyId);
                    record.viewed = viewed;
                    record.updated = now;
                    m_store.setViewed(record);
                }
                return apiOk(res, 200, {{"status", "updated"}, {"viewed", viewed}, {"files", files.size()}});
            }

            if (count == 5 && at(4) == "progress" && method == "DELETE") {
                m_store.removeViewed(user.id, hash, 0);
                return apiOk(res, 200, {{"status", "reset"}});
            }

            if (count == 6 && at(4) == "folders" && at(5) == "viewed" && method == "PUT") {
                if (!ensureMetadata(15)) return true;
                const json body = apiBody(req);
                std::string folder;
                if (!body.contains("path") || !body["path"].is_string() ||
                    !body.contains("viewed") || !body["viewed"].is_boolean() ||
                    !validFolder(apiString(body, "path"), folder)) {
                    return apiError(res, 400, "a valid folder path and viewed boolean are required");
                }
                std::vector<FileInfo> matches;
                { std::lock_guard<std::mutex> lock(m_mutex);
                  for (const FileInfo &file : torrent->rec.files) {
                      if (file.path.size() > folder.size() && file.path.compare(0, folder.size(), folder) == 0 &&
                          file.path[folder.size()] == '/') matches.push_back(file);
                  }
                }
                if (matches.empty()) return apiError(res, 404, "folder contains no torrent files");
                const bool viewed = body["viewed"].get<bool>();
                const int64_t now = static_cast<int64_t>(time(nullptr));
                for (const FileInfo &file : matches) {
                    ViewedRecord record = m_store.viewedFile(user.id, hash, file.legacyId);
                    record.viewed = viewed;
                    record.updated = now;
                    m_store.setViewed(record);
                }
                return apiOk(res, 200, {{"status", "updated"}, {"viewed", viewed}, {"files", matches.size()}});
            }

            if (count == 6 && at(4) == "folders" && at(5) == "progress" && method == "DELETE") {
                std::string folder;
                if (!validFolder(req.param("path"), folder)) return apiError(res, 400, "a valid folder path is required");
                std::vector<int> matches;
                { std::lock_guard<std::mutex> lock(m_mutex);
                  for (const FileInfo &file : torrent->rec.files) {
                      if (file.path.size() > folder.size() && file.path.compare(0, folder.size(), folder) == 0 &&
                          file.path[folder.size()] == '/') matches.push_back(file.legacyId);
                  }
                }
                if (matches.empty()) return apiError(res, 404, "folder contains no torrent files");
                for (int id : matches) m_store.removeViewed(user.id, hash, id);
                return apiOk(res, 200, {{"status", "reset"}, {"files", matches.size()}});
            }

            // GET/DELETE /api/v1/torrents/{hash}/cover — the server's own picture of the torrent
            // (an image file inside it, or a frame of its video). Served to the same cookie/Bearer
            // session as the rest of the library: no public poster URL, no external fetch.
            if (count == 5 && at(4) == "metadata") {
                if (method == "POST") {
                    if (!metadataRequest(hash)) {
                        return apiError(res, 503, "the metadata refresh queue is full");
                    }
                    return apiOk(res, 202, {{"status", "updating"}, {"hash", hash}});
                }
                if (get) {
                    bool updating = false;
                    {
                        std::lock_guard<std::mutex> lock(m_coverMutex);
                        updating = m_metadataForced.count(hash) != 0 ||
                                   m_metadataRunning.count(hash) != 0;
                    }
                    return apiOk(res, 200, {
                        {"hash", hash}, {"updating", updating},
                        {"status", updating ? "updating" : "updated"}
                    });
                }
                return apiError(res, 405, "method not allowed");
            }

            if (count == 5 && at(4) == "cover") {
                // DELETE drops the cached picture (the next cover is extracted again on request);
                // POST extracts it now, a form of refresh for the web interface
                if (method == "DELETE") {
                    coverForget(hash);
                    return apiOk(res, 200, {{"status", "dropped"}, {"hash", hash}});
                }
                if (method == "POST") {
                    std::string poster;
                    {
                        std::lock_guard<std::mutex> lock(m_mutex);
                        poster = torrent->rec.poster;
                    }
                    if (!poster.empty()) return apiError(res, 409, "this torrent has a poster of its own");
                    coverForget(hash);
                    coverRequest(hash);
                    return apiOk(res, 202, {{"status", "extracting"}, {"hash", hash}});
                }
                if (!get) return apiError(res, 405, "method not allowed");
                std::string bytes, type, source;
                if (!coverRead(hash, bytes, type, source)) {
                    return res.send(404, "application/json; charset=utf-8",
                                    json{{"error", "no cover for this torrent"}}.dump(),
                                    {{"X-P2Play-Cover", "none"}, {"Cache-Control", "no-store"}});
                }
                std::string etag = "\"" + hash + "-" + std::to_string(bytes.size()) + "\"";
                if (req.header("if-none-match") == etag) {
                    return res.send(304, type, "", {{"ETag", etag},
                                        {"Cache-Control", "private, max-age=86400"}});
                }
                return res.send(200, type, bytes,
                                {{"ETag", etag}, {"Cache-Control", "private, max-age=86400"},
                                 {"X-P2Play-Cover", source}});
            }

            if (count == 5 && at(4) == "cache" && get) {
                bool active = false, diskStored = false;
                int pieceLength = 0, pieceCount = 0;
                lt::sha1_hash key;
                lt::torrent_handle handle;
                json readers = json::array();
                {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    active = torrent->active;
                    diskStored = torrent->diskStored;
                    handle = torrent->handle;
                    pieceLength = torrent->pieceLength;
                    pieceCount = torrent->numPieces;
                    key = torrent->cacheKey;
                    for (const auto &window : torrent->windows) {
                        readers.push_back({{"start", window.second.first}, {"end", window.second.second},
                                           {"reader", window.first}});
                    }
                }
                const auto cache = m_cache ? m_cache->stats() : RamCache::Stats{};
                int64_t filled = 0;
                if (active) filled = m_cache && !diskStored ? m_cache->bytesOf(key) : handle.status().total_wanted_done;
                return apiOk(res, 200, {{"hash", hash}, {"active", active},
                                        {"capacity", diskStored && m_settings.diskCacheEnabled ? m_settings.diskCacheSize :
                                                     (m_cache && !diskStored ? m_settings.cacheSize : 0)},
                                        {"filled", filled},
                                        {"storage", diskStored ? "disk" : "ram"},
                                        {"piece_length", pieceLength}, {"piece_count", pieceCount},
                                        {"global_cache", {{"bytes", cache.bytes}, {"capacity", cache.capacity},
                                                           {"pieces", cache.pieces}, {"evicted", cache.evicted}}},
                                        {"readers", readers}});
            }

            if (count == 5 && at(4) == "peers" && get) {
                lt::torrent_handle handle;
                { std::lock_guard<std::mutex> lock(m_mutex); handle = torrent->active ? torrent->handle : lt::torrent_handle(); }
                json peers = json::array();
                if (handle.is_valid()) {
                    std::vector<lt::peer_info> values;
                    handle.get_peer_info(values);
                    for (const lt::peer_info &peer : values) {
                        peers.push_back({{"address", peer.ip.address().to_string() + ":" + std::to_string(peer.ip.port())},
                                         {"client", peer.client}, {"download_speed", peer.payload_down_speed},
                                         {"upload_speed", peer.payload_up_speed}, {"progress", peer.progress},
                                         {"seed", static_cast<bool>(peer.flags & lt::peer_info::seed)}});
                    }
                }
                return apiOk(res, 200, {{"hash", hash}, {"peers", peers}});
            }

            // GET serves cached metadata and starts a server-side probe on cache miss.
            // POST explicitly discards the old per-file cache and forces a fresh server probe.
            if (count == 7 && at(4) == "files" && at(6) == "metadata") {
                int index = -1;
                if (!parseFileIndex(at(5), index)) return apiError(res, 400, "file index is invalid");
                if (!ensureMetadata(kNativeInfoTimeout.count())) return true;
                FileInfo selected;
                if (!fileAt(index, selected)) return apiError(res, 404, "file not found");
                json media;
                bool hasCover = false;
                if (method == "POST") {
                    // An explicit refresh probes the torrent file itself; it must hold an
                    // active session even when the file table is already cached on disk.
                    if (!ensureMetadata(kNativeInfoTimeout.count(), true)) return true;
                    fileMediaForget(hash, index);
                } else if (get && fileMediaRead(hash, index, media, &hasCover)) {
                    return fileMediaResponse(index, selected, media, hasCover);
                } else if (get) {
                    // The cached result is absent, so the server-side probe needs the
                    // torrent stream. A cache hit above never wakes an idle torrent.
                    if (!ensureMetadata(kNativeInfoTimeout.count(), true)) return true;
                } else {
                    return apiError(res, 405, "method not allowed");
                }
                std::string probeError;
                if (!probeFileMedia(torrent, selected, index, media, &hasCover, probeError))
                    return apiError(res, 503, probeError.empty() ? "file metadata could not be read" : probeError);
                return fileMediaResponse(index, selected, media, hasCover);
            }

            if (count == 7 && at(4) == "files" && at(6) == "poster" && method == "POST") {
                if (user.rank < 50) {
                    return apiError(res, 403, "administrator rank is required to set a torrent poster");
                }
                int index = -1;
                if (!parseFileIndex(at(5), index)) return apiError(res, 400, "file index is invalid");
                if (!ensureMetadata(15)) return true;
                FileInfo selected;
                if (!fileAt(index, selected)) return apiError(res, 404, "file not found");
                json media;
                bool hasCover = false;
                if (!fileMediaRead(hash, index, media, &hasCover) || !hasCover) {
                    return apiError(res, 404, "probe this file and find an embedded cover first");
                }
                const std::string cacheKey = hash + "-f" + std::to_string(index);
                std::string bytes, type, source;
                if (!coverRead(cacheKey, bytes, type, source) || bytes.empty()) {
                    return apiError(res, 404, "the file's embedded cover is not cached");
                }
                const std::string posterPath =
                    m_config.httpPrefix + "/api/v1/torrents/" + hash + "/poster";
                std::string previousPoster;
                {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    previousPoster = torrent->rec.poster;
                    torrent->rec.poster = posterPath;
                }
                save(torrent);
                std::string error;
                if (!coverStore(hash, bytes, "client", error)) {
                    {
                        std::lock_guard<std::mutex> lock(m_mutex);
                        torrent->rec.poster = previousPoster;
                    }
                    save(torrent);
                    return apiError(res, 500, error.empty() ? "could not save the selected file poster" : error);
                }
                log("[Cover:%s] selected file poster promoted from index %d (%s)",
                    hash.c_str(), index, selected.path.c_str());
                return apiOk(res, 200, {{"status", "updated"}, {"hash", hash}, {"file_index", index}});
            }

            if (count == 7 && at(4) == "files" && at(6) == "cover" && get) {
                int index = -1;
                if (!parseFileIndex(at(5), index)) return apiError(res, 400, "file index is invalid");
                if (!ensureMetadata(15)) return true;
                FileInfo selected;
                if (!fileAt(index, selected)) return apiError(res, 404, "file not found");
                std::string bytes, type, source;
                const std::string cacheKey = hash + "-f" + std::to_string(index);
                if (!coverRead(cacheKey, bytes, type, source))
                    return res.send(404, "application/json; charset=utf-8",
                                    json{{"error", "no embedded cover for this file"}}.dump(),
                                    {{"X-P2Play-Cover", "none"}, {"Cache-Control", "no-store"}});
                const std::string etag = "\"" + cacheKey + "-" + std::to_string(bytes.size()) + "\"";
                if (req.header("if-none-match") == etag)
                    return res.send(304, type, "", {{"ETag", etag}, {"Cache-Control", "private, max-age=86400"}});
                return res.send(200, type, bytes,
                                {{"ETag", etag}, {"Cache-Control", "private, max-age=86400"},
                                 {"X-P2Play-Cover", source}});
            }

            if (count == 7 && at(4) == "files" && at(6) == "share" && method == "POST") {
                int index = -1;
                if (!parseFileIndex(at(5), index)) return apiError(res, 400, "file index is invalid");
                if (!ensureMetadata(15)) return true;
                FileInfo selected;
                if (!fileAt(index, selected)) return apiError(res, 404, "file not found");
                const std::string path = m_config.httpPrefix + "/api/v1/torrents/" + hash + "/files/" + std::to_string(index) +
                                         "/stream?token=" + user.token;
                return res.send(200, "application/json; charset=utf-8", json{{"url", path}, {"file", selected.path}}.dump(),
                                {{"Cache-Control", "no-store"}, {"Referrer-Policy", "no-referrer"}});
            }
            if (count == 7 && at(4) == "files" && at(6) == "stream" && get) {
                int index = -1;
                if (!parseFileIndex(at(5), index)) return apiError(res, 400, "file index is invalid");
                if (!ensureMetadata(kNativeInfoTimeout.count(), true)) return true;
                FileInfo selected;
                if (!fileAt(index, selected)) return apiError(res, 404, "file not found");
                stream(torrent, selected.legacyId, req, res);
                return true;
            }

            if (count == 7 && at(4) == "files") {
                int index = -1;
                if (!parseFileIndex(at(5), index)) return apiError(res, 400, "file index is invalid");
                FileInfo selected;
                if (!fileAt(index, selected)) return apiError(res, 404, "file not found");
                if (at(6) == "viewed" && method == "PUT") {
                    const json body = apiBody(req);
                    if (!body.contains("viewed") || !body["viewed"].is_boolean()) {
                        return apiError(res, 400, "viewed must be a boolean");
                    }
                    const bool viewed = body["viewed"].get<bool>();
                    ViewedRecord record = m_store.viewedFile(user.id, hash, selected.legacyId);
                    record.viewed = viewed;
                    record.updated = static_cast<int64_t>(time(nullptr));
                    m_store.setViewed(record);
                    return apiOk(res, 200, {{"status", "updated"}, {"viewed", viewed}});
                }
                if (at(6) == "progress" && method == "PUT") {
                    const json body = apiBody(req);
                    if (!body.contains("position") || !body["position"].is_number() ||
                        (body.contains("duration") && !body["duration"].is_number())) {
                        return apiError(res, 400, "position and optional duration must be numeric");
                    }
                    const double position = body["position"].get<double>();
                    const double duration = body.value("duration", 0.0);
                    if (!std::isfinite(position) || !std::isfinite(duration) || position < 0 || duration < 0) {
                        return apiError(res, 400, "position and duration must be finite non-negative numbers");
                    }
                    setPosition(user.id, hash, selected.legacyId, position, duration, true);
                    const ViewedRecord record = m_store.viewedFile(user.id, hash, selected.legacyId);
                    return apiOk(res, 200, {{"index", index}, {"position", record.timecode},
                                            {"duration", record.duration}, {"viewed", record.viewed}});
                }
                if (at(6) == "progress" && method == "DELETE") {
                    m_store.removeViewed(user.id, hash, selected.legacyId);
                    return apiOk(res, 200, {{"status", "reset"}});
                }
            }
        }

        if (count >= 2 && at(1) == "v1") {
            return apiError(res, 404, "not found");
        }
        return apiError(res, 404, "not found");
    }
}
