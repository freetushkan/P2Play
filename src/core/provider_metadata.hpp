#pragma once
#include <cstdint>
#include <cstdlib>
#include <cmath>
#include <string>
#include <utility>
#include <vector>
#include "mesh_identifier_tag.hpp"
#include "../../third_party/nlohmann/json.hpp"

namespace p2p::ProviderMetadata {
    namespace Endpoints {
        inline constexpr char kKinopoiskRatingBase[] = "https://rating.kinopoisk.ru/";
        inline constexpr char kImdbSuggestionBase[] = "https://v3.sg.media-imdb.com/suggestion/x/";
        inline constexpr char kCinemetaMetadataBase[] = "https://v3-cinemeta.strem.io/meta/";
    }
    using json = nlohmann::json;
    struct Rating { double value = 0.0; int64_t votes = 0; bool valid = false; };
    struct Suggestion { std::string id, title, kind, posterUrl; int year = 0; };
    struct Cinemeta { std::string title, posterUrl; double imdbRating = 0.0; int64_t imdbVotes = 0; bool hasImdbRating = false; };

    inline bool safePosterUrl(const std::string &url) {
        if (url.size() < 12 || url.size() > 2048 || url.rfind("https://", 0) != 0 ||
            url.find_first_of("\r\n\\\\") != std::string::npos) return false;
        const size_t pathStart = url.find('/', 8);
        const std::string host = url.substr(8, pathStart == std::string::npos ? std::string::npos : pathStart - 8);
        if (host.empty() || host.find('@') != std::string::npos || host.find(':') != std::string::npos ||
            host.find('.') == std::string::npos || host.find("..") != std::string::npos ||
            host.front() == '.' || host.back() == '.') return false;
        if (host.size() >= 6 && host.compare(host.size() - 6, 6, ".local") == 0) return false;
        if (host.size() >= 10 && host.compare(host.size() - 10, 10, ".localhost") == 0) return false;
        if (host.size() >= 9 && host.compare(host.size() - 9, 9, ".internal") == 0) return false;
        bool numericHost = true;
        for (unsigned char ch : host) {
            if (!((ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') ||
                  (ch >= '0' && ch <= '9') || ch == '.' || ch == '-')) return false;
            if (!(ch >= '0' && ch <= '9') && ch != '.') numericHost = false;
        }
        return !numericHost;
    }

    inline std::string trim(std::string value) {
        const size_t first = value.find_first_not_of(" \t\r\n");
        if (first == std::string::npos) return {};
        const size_t last = value.find_last_not_of(" \t\r\n");
        return value.substr(first, last - first + 1);
    }
    inline bool positiveInteger(const std::string &value, int64_t &result) {
        if (value.empty() || value.size() > 18) return false;
        for (unsigned char ch : value) if (ch < '0' || ch > '9') return false;
        char *end = nullptr; const long long parsed = std::strtoll(value.c_str(), &end, 10);
        if (!end || *end != '\0' || parsed <= 0) return false;
        result = parsed; return true;
    }
    inline bool finiteRating(const std::string &value, double &result) {
        if (value.empty() || value.size() > 16) return false;
        char *end = nullptr; const double parsed = std::strtod(value.c_str(), &end);
        if (!end || end == value.c_str() || *end != '\0' || !std::isfinite(parsed) || parsed < 0 || parsed > 10) return false;
        result = parsed; return true;
    }
    inline Rating parseXmlRating(const std::string &xml, const std::string &element) {
        Rating rating; const std::string open = "<" + element; const size_t start = xml.find(open);
        if (start == std::string::npos) return rating;
        const size_t headEnd = xml.find('>', start + open.size()); if (headEnd == std::string::npos) return rating;
        const size_t close = xml.find("</" + element + ">", headEnd + 1); if (close == std::string::npos) return rating;
        if (!finiteRating(trim(xml.substr(headEnd + 1, close - headEnd - 1)), rating.value)) return {};
        const std::string head = xml.substr(start, headEnd - start + 1);
        const size_t voteAt = head.find("num_vote=");
        if (voteAt != std::string::npos) {
            const size_t quoteAt = voteAt + 9;
            if (quoteAt < head.size() && (head[quoteAt] == '"' || head[quoteAt] == '\'')) {
                const char quote = head[quoteAt]; const size_t end = head.find(quote, quoteAt + 1);
                if (end != std::string::npos) positiveInteger(head.substr(quoteAt + 1, end - quoteAt - 1), rating.votes);
            }
        }
        rating.valid = true; return rating;
    }
    inline bool parseSuggestion(const std::string &body, const std::string &wantedId, Suggestion &out) {
        const json root = json::parse(body, nullptr, false); if (!root.is_object()) return false;
        const json values = root.value("d", json::array()); if (!values.is_array()) return false;
        for (const auto &entry : values) {
            if (!entry.is_object() || !entry.value("id", json()).is_string()) continue;
            const std::string id = entry["id"].get<std::string>(); if (!wantedId.empty() && id != wantedId) continue;
            Suggestion candidate; candidate.id = id; candidate.title = entry.value("l", std::string());
            candidate.kind = entry.value("qid", std::string()); candidate.year = entry.value("y", 0);
            const json image = entry.value("i", json::object());
            if (image.is_object()) candidate.posterUrl = image.value("imageUrl", std::string());
            out = std::move(candidate); return true;
        }
        return false;
    }
    inline bool parseSuggestionCandidates(const std::string &body, json &out) {
        const json root = json::parse(body, nullptr, false); if (!root.is_object()) return false;
        const json values = root.value("d", json::array()); if (!values.is_array()) return false;
        out = json::array();
        for (const auto &entry : values) {
            if (!entry.is_object() || !entry.value("id", json()).is_string()) continue;
            const std::string id = entry["id"].get<std::string>(), title = entry.value("l", std::string());
            if (id.empty() || title.empty()) continue;
            const json image = entry.value("i", json::object());
            out.push_back({{"id", id}, {"title", title}, {"year", entry.value("y", 0)},
                           {"kind", entry.value("qid", std::string())},
                           {"poster_url", image.is_object() ? image.value("imageUrl", std::string()) : std::string()}});
            if (out.size() >= 10) break;
        }
        return true;
    }
    inline bool parseCinemeta(const std::string &body, Cinemeta &out) {
        const json root = json::parse(body, nullptr, false); if (!root.is_object()) return false;
        const json meta = root.value("meta", json::object()); if (!meta.is_object()) return false;
        Cinemeta result; result.title = meta.value("name", std::string());
        result.posterUrl = meta.value("poster", std::string());
        const json rating = meta.value("imdbRating", json());
        if (rating.is_string()) result.hasImdbRating = finiteRating(rating.get<std::string>(), result.imdbRating);
        else if (rating.is_number()) {
            result.imdbRating = rating.get<double>();
            result.hasImdbRating = std::isfinite(result.imdbRating) && result.imdbRating >= 0 && result.imdbRating <= 10;
        }
        out = std::move(result); return true;
    }
    struct LookupResult {
        double imdbRating = 0.0, kinopoiskRating = 0.0;
        int64_t imdbVotes = 0, kinopoiskVotes = 0;
        std::string originalTitle, posterUrl;
    };

    // Resolve only provider IDs already attached to a catalog record. The callback
    // owns the bounded HTTPS transport; this helper does not know about torrents,
    // activation, file reads, or persistent library state.
    template <typename Fetch>
    inline bool lookup(const std::vector<std::string> &tags, Fetch &&fetch,
                       LookupResult &out, std::string *error = nullptr) {
        out = LookupResult();
        std::string imdbId, kpId;
        for (const std::string &tag : tags) {
            MeshIdentifierTag::Identifier identifier;
            if (!MeshIdentifierTag::parseIdentifierTagOrLegacy(tag, &identifier)) continue;
            if (identifier.provider == "imdb" && imdbId.empty()) imdbId = identifier.value;
            else if (identifier.provider == "kinopoisk" && kpId.empty()) kpId = identifier.value;
        }
        if (imdbId.empty() && kpId.empty()) {
            if (error) error->clear();
            return false;
        }

        bool receivedData = false;
        std::string response, contentType, fetchError;
        if (!kpId.empty()) {
            const std::string url = Endpoints::kKinopoiskRatingBase + kpId + ".xml";
            if (fetch(url, 128u * 1024u, response, contentType, fetchError)) {
                receivedData = true;
                const Rating kp = parseXmlRating(response, "kp_rating");
                const Rating imdb = parseXmlRating(response, "imdb_rating");
                if (kp.valid) { out.kinopoiskRating = kp.value; out.kinopoiskVotes = kp.votes; }
                if (imdb.valid) { out.imdbRating = imdb.value; out.imdbVotes = imdb.votes; }
            }
        }

        if (!imdbId.empty()) {
            Suggestion suggestion;
            const std::string url = Endpoints::kImdbSuggestionBase + imdbId + ".json";
            if (fetch(url, 1024u * 1024u, response, contentType, fetchError) &&
                parseSuggestion(response, imdbId, suggestion)) {
                receivedData = true;
                out.originalTitle = suggestion.title;
                if (safePosterUrl(suggestion.posterUrl)) out.posterUrl = suggestion.posterUrl;
                const std::string type =
                    (suggestion.kind == "tvSeries" || suggestion.kind == "tvEpisode") ? "series" : "movie";
                const std::string cinemetaUrl =
                    Endpoints::kCinemetaMetadataBase + type + "/" + imdbId + ".json";
                if (fetch(cinemetaUrl, 1024u * 1024u, response, contentType, fetchError)) {
                    Cinemeta meta;
                    if (parseCinemeta(response, meta)) {
                        receivedData = true;
                        if (safePosterUrl(meta.posterUrl)) out.posterUrl = meta.posterUrl;
                        if (!meta.title.empty()) out.originalTitle = meta.title;
                        if (meta.hasImdbRating && out.imdbRating <= 0.0) out.imdbRating = meta.imdbRating;
                    }
                }
            }
        }

        if (error) *error = receivedData ? std::string() : fetchError;
        return receivedData;
    }


} // namespace p2p::ProviderMetadata
