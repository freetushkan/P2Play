#ifndef P2P_MESH_IDENTIFIER_TAG_HPP
#define P2P_MESH_IDENTIFIER_TAG_HPP

#include <algorithm>
#include <cctype>
#include <string>

namespace p2p::MeshIdentifierTag {

    struct Identifier {
        std::string provider;
        std::string value;
    };

    inline bool providerChar(char value, bool first) noexcept {
        return (value >= 'a' && value <= 'z') ||
               (!first && value >= '0' && value <= '9') ||
               (!first && (value == '_' || value == '-'));
    }

    inline bool valueChar(char value) noexcept {
        return (value >= 'a' && value <= 'z') ||
               (value >= 'A' && value <= 'Z') ||
               (value >= '0' && value <= '9') ||
               value == '.' || value == '_' || value == '~' ||
               value == '+' || value == '-';
    }

    // Canonical record tag: id:<provider>:<opaque-provider-value>.
    // The value is not assumed to be numeric (IMDb IDs start with "tt").
    inline bool parseIdentifierTag(const std::string &tag, Identifier *out = nullptr) {
        if (tag.size() < 6 || tag.compare(0, 3, "id:") != 0) return false;
        const size_t separator = tag.find(':', 3);
        if (separator == std::string::npos || separator == 3 || separator - 3 > 24) return false;
        const size_t valueStart = separator + 1;
        if (valueStart >= tag.size() || tag.size() - valueStart > 96) return false;
        for (size_t i = 3; i < separator; ++i) {
            if (!providerChar(tag[i], i == 3)) return false;
        }
        for (size_t i = valueStart; i < tag.size(); ++i) {
            if (!valueChar(tag[i])) return false;
        }
        std::string provider = tag.substr(3, separator - 3);
        std::string value = tag.substr(valueStart);
        if (provider == "imdb") {
            std::string digits = value.rfind("tt", 0) == 0 ? value.substr(2) : value;
            if (digits.empty() || digits.size() > 94) return false;
            for (unsigned char ch : digits) if (ch < '0' || ch > '9') return false;
            value = "tt" + digits;
        } else if (provider == "kinopoisk") {
            if (value.empty() || value.size() > 12) return false;
            for (unsigned char ch : value) if (ch < '0' || ch > '9') return false;
            const size_t firstNonZero = value.find_first_not_of('0');
            if (firstNonZero == std::string::npos) return false;
            value.erase(0, firstNonZero);
        } else {
            bool numeric = true;
            for (unsigned char ch : value) {
                if (ch < '0' || ch > '9') { numeric = false; break; }
            }
            if (numeric) {
                const size_t firstNonZero = value.find_first_not_of('0');
                if (firstNonZero == std::string::npos) return false;
                value.erase(0, firstNonZero);
            }
        }
        if (out) {
            out->provider = std::move(provider);
            out->value = std::move(value);
        }
        return true;
    }

    inline bool parseIdentifierTagOrLegacy(const std::string &tag, Identifier *out = nullptr) {
        if (parseIdentifierTag(tag, out)) return true;
        std::string folded = tag;
        std::transform(folded.begin(), folded.end(), folded.begin(),
                       [](unsigned char ch) { return static_cast<char>(std::tolower(ch)); });
        std::string provider, value;
        if (folded.rfind("imdb:", 0) == 0) {
            provider = "imdb";
            value = tag.substr(5);
        } else if (folded.rfind("kp:", 0) == 0) {
            provider = "kinopoisk";
            value = tag.substr(3);
        } else if (folded.rfind("kinopoisk:", 0) == 0) {
            provider = "kinopoisk";
            value = tag.substr(10);
        } else {
            return false;
        }
        return parseIdentifierTag("id:" + provider + ":" + value, out);
    }

    // Tag searches accept the canonical typed tag, supported legacy forms, or the
    // provider's bare ID as shown in the UI (IMDb tt... / numeric Kinopoisk).
    inline bool matchesTagQuery(const std::string &tag, const std::string &query) {
        if (tag == query) return true;
        Identifier stored, requested;
        if (!parseIdentifierTagOrLegacy(tag, &stored)) return false;
        std::string foldedQuery = query;
        std::transform(foldedQuery.begin(), foldedQuery.end(), foldedQuery.begin(),
                       [](unsigned char ch) { return static_cast<char>(std::tolower(ch)); });
        if (parseIdentifierTagOrLegacy(foldedQuery, &requested))
            return stored.provider == requested.provider && stored.value == requested.value;

        if (foldedQuery.rfind("tt", 0) == 0) {
            if (parseIdentifierTag("id:imdb:" + foldedQuery, &requested))
                return stored.provider == "imdb" && stored.value == requested.value;
        } else if (!foldedQuery.empty() &&
                   std::all_of(foldedQuery.begin(), foldedQuery.end(), [](unsigned char ch) {
                       return ch >= '0' && ch <= '9';
                   })) {
            if (parseIdentifierTag("id:kinopoisk:" + foldedQuery, &requested))
                return stored.provider == "kinopoisk" && stored.value == requested.value;
        }
        return false;
    }

    inline bool isIdentifierTag(const std::string &tag) noexcept {
        if (parseIdentifierTagOrLegacy(tag)) return true;
        // Reserve malformed id: values so they cannot leak into category search.
        return tag.rfind("id:", 0) == 0;
    }

} // namespace p2p::MeshIdentifierTag

#endif // P2P_MESH_IDENTIFIER_TAG_HPP
