#pragma once

// Short-lived in-memory ownership for read-only torrent previews. The grant's
// expiry is idle-based: every authenticated access refreshes it, while untouched
// previews are reclaimed without persisting them as library entries.

#include <chrono>
#include <map>
#include <string>

namespace p2p::PreviewLeaseCache {

    using Clock = std::chrono::steady_clock;
    using Grants = std::map<std::string, Clock::time_point>;

    constexpr auto kIdleTtl = std::chrono::minutes(10);

    inline void grant(Grants &grants, const std::string &user, Clock::time_point now) {
        grants[user] = now + kIdleTtl;
    }

    inline bool touch(Grants &grants, const std::string &user, Clock::time_point now) {
        const auto found = grants.find(user);
        if (found == grants.end()) return false;
        if (found->second <= now) {
            grants.erase(found);
            return false;
        }
        found->second = now + kIdleTtl;
        return true;
    }

    inline void expire(Grants &grants, Clock::time_point now) {
        for (auto it = grants.begin(); it != grants.end();) {
            if (it->second <= now) it = grants.erase(it);
            else ++it;
        }
    }

} // namespace p2p::PreviewLeaseCache
