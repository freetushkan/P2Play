#ifndef P2P_TORRENT_TAGS_HPP
#define P2P_TORRENT_TAGS_HPP

#include "mesh_identifier_tag.hpp"
#include "../../third_party/nlohmann/json.hpp"

#include <algorithm>
#include <string>
#include <utility>
#include <vector>

namespace p2p::TorrentTags {

    constexpr size_t kMaxTags = 64;
    constexpr size_t kMaxTagBytes = 128;

    inline bool valid(const std::string &tag) noexcept {
        if (tag.empty() || tag.size() > kMaxTagBytes) return false;
        for (unsigned char ch : tag) {
            if (ch < 0x20 || ch == 0x7f) return false;
        }
        if (tag.rfind("id:", 0) == 0) return MeshIdentifierTag::parseIdentifierTag(tag);
        return MeshCategoryTag::parseCategoryTag(tag);
    }

    inline bool fromJson(const nlohmann::json &value, std::vector<std::string> &tags,
                         std::string *error = nullptr) {
        tags.clear();
        if (value.is_null()) return true;
        if (!value.is_array()) {
            if (error) *error = "tags must be an array";
            return false;
        }
        if (value.size() > kMaxTags) {
            if (error) *error = "a torrent may have at most 64 tags";
            return false;
        }
        for (const auto &item : value) {
            if (!item.is_string()) {
                if (error) *error = "each tag must be a string";
                return false;
            }
            const std::string tag = item.get<std::string>();
            if (!valid(tag)) {
                if (error) *error = "tag must be category:<label> or id:<provider>:<value>";
                return false;
            }
            if (std::find(tags.begin(), tags.end(), tag) == tags.end()) tags.push_back(std::move(tag));
        }
        return true;
    }

    inline bool merge(std::vector<std::string> &stored, const std::vector<std::string> &incoming,
                      std::string *error = nullptr) {
        std::vector<std::string> next = stored;
        for (const auto &tag : incoming) {
            if (!valid(tag)) {
                if (error) *error = "tag must be category:<label> or id:<provider>:<value>";
                return false;
            }
            if (std::find(next.begin(), next.end(), tag) == next.end()) next.push_back(tag);
        }
        if (next.size() > kMaxTags) {
            if (error) *error = "a torrent may have at most 64 tags";
            return false;
        }
        stored = std::move(next);
        return true;
    }

    inline std::string firstCategory(const std::vector<std::string> &tags) {
        for (const auto &tag : tags) {
            std::string label;
            if (MeshCategoryTag::parseCategoryTag(tag, &label)) return label;
        }
        return {};
    }

} // namespace p2p::TorrentTags

#endif // P2P_TORRENT_TAGS_HPP
