#pragma once

// User-assigned library marks, distinct from MediaMesh catalog tags.
// Canonical storage is an array; older comma-separated strings are migrated on read.
#include <algorithm>
#include <cstddef>
#include <string>
#include <utility>
#include <vector>

#include "../../third_party/nlohmann/json.hpp"

namespace p2p::TorrentMarks {
    using json = nlohmann::json;
    inline constexpr std::size_t kMaxMarkLength = 128;
    inline constexpr std::size_t kMaxMarkCount = 64;
    inline constexpr std::size_t kMaxInputBytes = 16384;

    inline std::string trim(std::string value) {
        const std::size_t first = value.find_first_not_of(" \t\r\n");
        if (first == std::string::npos) return {};
        const std::size_t last = value.find_last_not_of(" \t\r\n");
        return value.substr(first, last - first + 1);
    }

    inline bool append(std::vector<std::string> &out, std::string value,
                       std::string *error = nullptr) {
        value = trim(std::move(value));
        if (value.empty()) return true;
        if (value.size() > kMaxMarkLength ||
            std::any_of(value.begin(), value.end(), [](unsigned char ch) {
                return ch < 0x20 || ch == 0x7f;
            })) {
            if (error) *error = "each mark must be 1 to 128 characters without control characters";
            return false;
        }
        if (std::find(out.begin(), out.end(), value) != out.end()) return true;
        if (out.size() >= kMaxMarkCount) {
            if (error) *error = "a torrent may have at most 64 marks";
            return false;
        }
        out.push_back(std::move(value));
        return true;
    }

    inline bool parseText(const std::string &text, std::vector<std::string> &out,
                          std::string *error = nullptr) {
        out.clear();
        if (error) error->clear();
        if (text.size() > kMaxInputBytes) {
            if (error) *error = "marks input exceeds 16384 bytes";
            return false;
        }
        std::size_t pos = 0;
        while (pos <= text.size()) {
            const std::size_t end = text.find(',', pos);
            if (!append(out, text.substr(pos, end == std::string::npos ? std::string::npos : end - pos), error)) {
                out.clear();
                return false;
            }
            if (end == std::string::npos) break;
            pos = end + 1;
        }
        return true;
    }

    inline bool fromJson(const json &value, std::vector<std::string> &out,
                         std::string *error = nullptr) {
        out.clear();
        if (error) error->clear();
        if (value.is_string()) {
            if (parseText(value.get<std::string>(), out, error)) return true;
            out.clear();
            return false;
        }
        if (!value.is_array()) {
            if (error) *error = "marks must be an array of strings or a comma-separated string";
            return false;
        }
        for (const json &item : value) {
            if (!item.is_string()) {
                if (error) *error = "each mark must be a string";
                out.clear();
                return false;
            }
            std::vector<std::string> parsed;
            if (!parseText(item.get<std::string>(), parsed, error)) {
                out.clear();
                return false;
            }
            for (std::string &mark : parsed) {
                if (!append(out, std::move(mark), error)) {
                    out.clear();
                    return false;
                }
            }
        }
        return true;
    }

    inline std::string join(const std::vector<std::string> &marks) {
        std::string result;
        for (const std::string &mark : marks) {
            if (mark.empty()) continue;
            if (!result.empty()) result += ", ";
            result += mark;
        }
        return result;
    }

} // namespace p2p::TorrentMarks
