#include "provider_metadata.hpp"
#include "cover_policy.hpp"
#include <cassert>
#include <cmath>
#include <iostream>
int main() {
 using namespace p2p::ProviderMetadata;
 Rating kp=parseXmlRating("<?xml version=\"1.0\"?><rating><kp_rating num_vote=\"3490\">6.295</kp_rating><imdb_rating num_vote=\"16055\">6.4</imdb_rating></rating>","kp_rating");
 assert(kp.valid && std::fabs(kp.value-6.295)<.0001 && kp.votes==3490);
 Rating imdb=parseXmlRating("<rating><imdb_rating num_vote='16055'>6.4</imdb_rating></rating>","imdb_rating");
 assert(imdb.valid && std::fabs(imdb.value-6.4)<.0001 && imdb.votes==16055);
 assert(!parseXmlRating("<rating><kp_rating>NaN</kp_rating></rating>","kp_rating").valid);
 assert(!parseXmlRating("<rating><kp_rating>11</kp_rating></rating>","kp_rating").valid);
 Suggestion suggestion;
 assert(parseSuggestion(R"({"d":[{"id":"tt0339535","l":"The Professional","qid":"movie","y":2003,"i":{"imageUrl":"https://img.example/poster.jpg"}}]})","tt0339535",suggestion));
 assert(suggestion.title=="The Professional" && suggestion.posterUrl=="https://img.example/poster.jpg");
 assert(!parseSuggestion(R"({"d":[{"id":"tt0339535","l":"X"}]})","tt0000001",suggestion));
 Cinemeta meta;
 assert(parseCinemeta(R"({"meta":{"name":"The Professional","imdbRating":"8.4","poster":"https://img.example/p.jpg"}})",meta));
 assert(meta.title=="The Professional" && meta.hasImdbRating && std::fabs(meta.imdbRating-8.4)<.001);
 json candidates; assert(parseSuggestionCandidates(R"({"d":[{"id":"tt0339535","l":"The Professional","y":2003,"qid":"movie"}]})",candidates));
 assert(candidates.size()==1 && candidates[0]["id"]=="tt0339535");

 // The shared resolver is used by both library-owned background refreshes and the
 // read-only catalog route. Exercise it with a fake transport: no torrent is created,
 // activated or inspected while provider data is resolved from the record's tags.
 std::vector<std::string> requestedUrls;
 auto fakeFetch = [&](const std::string &url, size_t maxBytes, std::string &body,
                      std::string &contentType, std::string &error) {
     requestedUrls.push_back(url);
     error.clear();
     contentType = "application/json";
     if (url == std::string(Endpoints::kKinopoiskRatingBase) + "301.xml") {
         assert(maxBytes == 128u * 1024u);
         body = "<rating><kp_rating num_vote='1234'>7.1</kp_rating>"
                "<imdb_rating num_vote='5678'>6.9</imdb_rating></rating>";
         contentType = "application/xml";
         return true;
     }
     if (url == std::string(Endpoints::kImdbSuggestionBase) + "tt0339535.json") {
         assert(maxBytes == 1024u * 1024u);
         body = R"({"d":[{"id":"tt0339535","l":"Suggested title","qid":"movie",
                           "i":{"imageUrl":"https://img.example/suggestion.jpg"}}]})";
         return true;
     }
     if (url == std::string(Endpoints::kCinemetaMetadataBase) + "movie/tt0339535.json") {
         assert(maxBytes == 1024u * 1024u);
         body = R"({"meta":{"name":"Cinemeta title","imdbRating":"8.4",
                             "poster":"https://img.example/cinemeta.jpg"}})";
         return true;
     }
     error = "unexpected provider URL";
     return false;
 };
 LookupResult resolved;
 std::string lookupError;
 assert(lookup({"id:imdb:tt0339535", "id:kinopoisk:301", "category:drama"}, fakeFetch, resolved, &lookupError));
 assert(lookupError.empty() && requestedUrls.size() == 3);
 assert(requestedUrls[0] == std::string(Endpoints::kKinopoiskRatingBase) + "301.xml");
 assert(requestedUrls[1] == std::string(Endpoints::kImdbSuggestionBase) + "tt0339535.json");
 assert(requestedUrls[2] == std::string(Endpoints::kCinemetaMetadataBase) + "movie/tt0339535.json");
 assert(std::fabs(resolved.kinopoiskRating - 7.1) < .001 && resolved.kinopoiskVotes == 1234);
 assert(std::fabs(resolved.imdbRating - 6.9) < .001 && resolved.imdbVotes == 5678);
 assert(resolved.originalTitle == "Cinemeta title");
 assert(resolved.posterUrl == "https://img.example/cinemeta.jpg");
 assert(safePosterUrl("https://img.example/poster.jpg"));
 assert(!safePosterUrl("http://img.example/poster.jpg"));
 assert(!safePosterUrl("https://127.0.0.1/poster.jpg"));
 assert(!safePosterUrl("https://printer.local/poster.jpg"));
 assert(!safePosterUrl("https://user@img.example/poster.jpg"));

 int unexpectedCalls = 0;
 auto noProviderFetch = [&](const std::string &, size_t, std::string &, std::string &, std::string &) {
     ++unexpectedCalls;
     return false;
 };
 assert(!lookup({"category:drama", "id:tmdb:movie-42"}, noProviderFetch, resolved, &lookupError));
 assert(lookupError.empty() && unexpectedCalls == 0);

 // The typed IMDb tag stored on MediaMesh records resolves to the exact
 // IMDb/Cinemeta endpoints expected for the provider's canonical identifier.
 std::vector<std::string> imdbUrls;
 auto exactImdbFetch = [&](const std::string &url, size_t, std::string &body,
                            std::string &contentType, std::string &error) {
     imdbUrls.push_back(url);
     contentType = "application/json";
     error.clear();
     if (url == std::string(Endpoints::kImdbSuggestionBase) + "tt0119303.json") {
         body = R"({"d":[{"id":"tt0119303","l":"Example title","qid":"movie",
                          "i":{"imageUrl":"https://img.example/tt0119303.jpg"}}]})";
         return true;
     }
     if (url == std::string(Endpoints::kCinemetaMetadataBase) + "movie/tt0119303.json") {
         body = R"({"meta":{"name":"Example title","poster":"https://img.example/tt0119303-cinemeta.jpg"}})";
         return true;
     }
     error = "unexpected provider URL";
     return false;
 };
 LookupResult exactImdb;
 assert(lookup({"id:imdb:tt0119303"}, exactImdbFetch, exactImdb, &lookupError));
 assert(imdbUrls.size() == 2);
 assert(imdbUrls[0] == std::string(Endpoints::kImdbSuggestionBase) + "tt0119303.json");
 assert(imdbUrls[1] == std::string(Endpoints::kCinemetaMetadataBase) + "movie/tt0119303.json");
 assert(exactImdb.posterUrl == "https://img.example/tt0119303-cinemeta.jpg");
 using namespace p2p::CoverPolicy;
 const std::vector<std::string> imdbPosterTags = {"id:imdb:tt0119303", "category:Drama"};
 assert(hasImdbPosterId(imdbPosterTags));
 assert(shouldPrioritizeImdbPoster(true, imdbPosterTags, false));
 assert(!shouldPrioritizeImdbPoster(false, imdbPosterTags, false));
 assert(!shouldPrioritizeImdbPoster(true, imdbPosterTags, true));
 assert(!hasImdbPosterId({"id:tmdb:movie-42", "category:Drama"}));
 assert(!hasImdbPosterId({"id:kinopoisk:301", "category:Drama"}));
 Mode mode = Mode::Off;
 assert(parse("all", &mode) && mode == Mode::All);
 assert(parse("library", &mode) && mode == Mode::Library);
 assert(parse("off", &mode) && mode == Mode::Off);
 assert(!parse("yes", &mode));
 assert(allowsProviderLookup(true, false));
 assert(allowsProviderLookup(false, true));
 assert(!allowsProviderLookup(false, false));
 assert(allowsContent(Mode::All, false));
 assert(allowsContent(Mode::All, true));
 assert(allowsContent(Mode::Library, true));
 assert(!allowsContent(Mode::Library, false));
 assert(!allowsContent(Mode::Off, true));
 assert(!allowsContent(Mode::Off, false));
 assert(expired(1000, 100, 900));
 assert(!expired(1000, 200, 900));
 assert(!expired(1000, 0, 900));
 std::cout<<"PASS provider metadata and cover policy parser\n";
}
