#include "preview_lease_cache.hpp"

#include <cassert>
#include <chrono>
#include <iostream>

int main() {
    using namespace p2p::PreviewLeaseCache;
    const auto start = Clock::time_point{} + std::chrono::hours(1);
    Grants grants;

    grant(grants, "alice", start);
    grant(grants, "bob", start);
    assert(grants.size() == 2);
    assert(grants.at("alice") == start + kIdleTtl);

    // Activity immediately before expiry extends only that user's idle window.
    const auto aliceAccess = start + kIdleTtl - std::chrono::seconds(1);
    assert(touch(grants, "alice", aliceAccess));
    assert(grants.at("alice") == aliceAccess + kIdleTtl);
    assert(!touch(grants, "missing", aliceAccess));

    // The untouched grant expires while the recently used result remains cached.
    const auto firstExpiry = start + kIdleTtl;
    expire(grants, firstExpiry);
    assert(grants.count("bob") == 0);
    assert(grants.count("alice") == 1);

    // Sliding TTL keeps moving with real accesses, then expires at the idle boundary.
    const auto secondAccess = aliceAccess + kIdleTtl - std::chrono::seconds(1);
    assert(touch(grants, "alice", secondAccess));
    assert(!touch(grants, "alice", secondAccess + kIdleTtl));
    assert(grants.empty());

    std::cout << "PASS preview cache: per-user sliding TTL, last-access refresh and idle expiry\n";
}
