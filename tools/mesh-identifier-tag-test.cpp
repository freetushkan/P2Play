#include "mesh_identifier_tag.hpp"

#include <cassert>
#include <iostream>
#include <string>

int main() {
    using p2p::MeshIdentifierTag::Identifier;
    using p2p::MeshIdentifierTag::isIdentifierTag;
    using p2p::MeshIdentifierTag::parseIdentifierTag;

    Identifier id;
    assert(parseIdentifierTag("id:x:y", &id));
    assert(id.provider == "x" && id.value == "y");
    assert(parseIdentifierTag("id:imdb:tt0133093", &id));
    assert(id.provider == "imdb" && id.value == "tt0133093");
    assert(parseIdentifierTag("id:imdb:tt12", &id));
    assert(id.provider == "imdb" && id.value == "tt12");
    assert(parseIdentifierTag("id:imdb:0133093", &id));
    assert(id.provider == "imdb" && id.value == "tt0133093");
    assert(parseIdentifierTag("id:kinopoisk:000301", &id));
    assert(id.provider == "kinopoisk" && id.value == "301");
    assert(!parseIdentifierTag("id:kinopoisk:0"));
    assert(parseIdentifierTag("id:tmdb:movie-42", &id));
    assert(id.provider == "tmdb" && id.value == "movie-42");
    assert(parseIdentifierTag("id:custom_provider:A.42+v2", &id));

    assert(!parseIdentifierTag("id::123"));
    assert(!parseIdentifierTag("id:IMDb:tt0133093"));
    assert(!parseIdentifierTag("id:imdb:tt"));
    assert(!parseIdentifierTag("id:tmdb:has space"));
    assert(!parseIdentifierTag("id:tmdb:bad\\value"));
    assert(!parseIdentifierTag("id:tmdb:x:y"));
    assert(!parseIdentifierTag("id:tmdb:" + std::string(97, 'x')));

    assert(isIdentifierTag("id:imdb:tt0133093"));
    assert(!isIdentifierTag("kinopoisk:301"));
    assert(!isIdentifierTag("imdb:tt0133093"));
    assert(!isIdentifierTag("kp:301"));
    assert(!isIdentifierTag("drama"));
    assert(isIdentifierTag("id:bad value:123"));

    using p2p::MeshIdentifierTag::matchesTagQuery;
    assert(matchesTagQuery("id:imdb:tt0099558", "tt0099558"));
    assert(matchesTagQuery("id:imdb:tt12", "tt12"));
    assert(matchesTagQuery("id:imdb:tt0099558", "TT0099558"));
    assert(!matchesTagQuery("id:imdb:tt0099558", "imdb:tt0099558"));
    assert(matchesTagQuery("id:imdb:tt0099558", "id:imdb:tt0099558"));
    assert(!matchesTagQuery("id:imdb:tt0099558", "tt0099559"));
    assert(matchesTagQuery("id:kinopoisk:7129031", "7129031"));
    assert(!matchesTagQuery("id:kinopoisk:7129031", "kp:7129031"));
    assert(!matchesTagQuery("drama", "tt0099558"));
    assert(!matchesTagQuery("id:kinopoisk:7129031", "tt0099558"));

    std::cout << "PASS MediaMesh identifier tag contract\n";
}
