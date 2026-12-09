#include "torrent_tags.hpp"

#include <cassert>
#include <iostream>

int main() {
    using p2p::TorrentTags::firstCategory;
    using p2p::TorrentTags::fromJson;
    using p2p::TorrentTags::merge;
    using p2p::TorrentTags::valid;

    nlohmann::json serialized = nlohmann::json::array({
        "category:Movie", "id:imdb:tt0133093", "id:kinopoisk:301", "category:Movie"
    });
    std::vector<std::string> tags;
    std::string error;
    assert(fromJson(serialized, tags, &error));
    assert(tags.size() == 3);
    assert(tags[0] == "category:Movie");
    assert(firstCategory(tags) == "Movie");
    assert(valid("category:Drama"));
    assert(!valid("Movie"));
    assert(!valid("category:"));
    assert(!valid("category: trailing "));
    assert(!valid("imdb:tt0133093"));
    assert(!valid("id:imdb:bad value"));
    assert(valid("id:tmdb:movie-42"));
    assert(valid("id:imdb:tt12"));
    assert(!valid("id:tmdb:bad value"));

    const std::vector<std::string> next = {"category:Drama", "id:imdb:tt0133093"};
    assert(merge(tags, next, &error));
    assert(tags.size() == 4);
    assert(tags[3] == "category:Drama");

    assert(fromJson(nlohmann::json(), tags, &error));
    assert(tags.empty());
    assert(!fromJson(nlohmann::json("not an array"), tags, &error));
    assert(!fromJson(nlohmann::json::array({1}), tags, &error));
    assert(!fromJson(nlohmann::json::array({"id:bad provider:1"}), tags, &error));
    assert(!fromJson(nlohmann::json::array({"Movie"}), tags, &error));
    assert(!fromJson(nlohmann::json::array({"imdb:tt0133093"}), tags, &error));

    std::vector<std::string> full;
    for (size_t i = 0; i < p2p::TorrentTags::kMaxTags; ++i) full.push_back("category:tag-" + std::to_string(i));
    assert(!merge(full, {"category:overflow"}, &error));
    assert(full.size() == p2p::TorrentTags::kMaxTags);

    nlohmann::json roundTrip = tags;
    std::vector<std::string> restored;
    assert(fromJson(roundTrip, restored, &error));
    assert(restored == tags);

    std::cout << "PASS P2Play library tag persistence contract\n";
}
