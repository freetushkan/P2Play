#pragma once

#include <cstdint>
#include <string>

namespace p2p::CoverPolicy {
    enum class Mode { All, Library, Off };

    inline bool parse(const std::string &value, Mode *mode) {
        if (mode == nullptr) return false;
        if (value == "all") *mode = Mode::All;
        else if (value == "library") *mode = Mode::Library;
        else if (value == "off") *mode = Mode::Off;
        else return false;
        return true;
    }

    inline const char *toString(Mode mode) {
        switch (mode) {
            case Mode::All: return "all";
            case Mode::Library: return "library";
            case Mode::Off: return "off";
        }
        return "library";
    }

    // Provider lookups use only known IDs and do not read torrent content.
    // They are allowed for any currently authorized library/preview owner.
    inline bool allowsProviderLookup(bool libraryOwner, bool previewOwner) {
        return libraryOwner || previewOwner;
    }

    // Content probing is opt-in by scope and independent of provider lookups.
    inline bool allowsContent(Mode mode, bool libraryOwner) {
        return mode == Mode::All || (mode == Mode::Library && libraryOwner);
    }

    inline bool expired(int64_t now, int64_t lastAccess, int64_t ttl) {
        return now >= lastAccess && lastAccess > 0 && ttl > 0 && now - lastAccess >= ttl;
    }
}
