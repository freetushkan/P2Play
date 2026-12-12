#include "torrent_marks.hpp"

#include <cassert>
#include <string>
#include <vector>

int main() {
    using p2p::TorrentMarks::fromJson;
    using p2p::TorrentMarks::join;
    using p2p::TorrentMarks::json;
    using p2p::TorrentMarks::parseText;

    std::vector<std::string> marks;
    std::string error;
    assert(parseText(" Drama, Adventure ,, Drama, Mystery ", marks, &error));
    assert((marks == std::vector<std::string>{"Drama", "Adventure", "Mystery"}));
    assert(join(marks) == "Drama, Adventure, Mystery");

    assert(fromJson(json("Legacy, Comedy"), marks, &error));
    assert((marks == std::vector<std::string>{"Legacy", "Comedy"}));
    assert(fromJson(json::array({"Documentary", "Drama", "Documentary"}), marks, &error));
    assert((marks == std::vector<std::string>{"Documentary", "Drama"}));
    assert(!fromJson(json::array({"Valid", 42}), marks, &error));
    assert(marks.empty() && !error.empty());

    assert(parseText("", marks, &error) && marks.empty());
    assert(!parseText(std::string(129, 'x'), marks, &error));
}
