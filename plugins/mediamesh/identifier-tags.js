(function (root, factory) {
    "use strict";
    var api = factory();
    if (typeof module === "object" && module.exports) module.exports = api;
    if (root) root.MediaMeshIdentifierTags = api;
}(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this), function () {
    "use strict";
    var aliases = { kp: "kinopoisk", themoviedb: "tmdb", thetvdb: "tvdb", myanimelist: "mal" };
    var labels = { imdb: "IMDb", kinopoisk: "Kinopoisk", tmdb: "TMDb", tvdb: "TVDB",
        tvmaze: "TVmaze", mal: "MyAnimeList", anilist: "AniList" };
    function parse(tag) {
        if (typeof tag !== "string") return null;
        var text = tag.trim(), provider = "", value = "";
        var match = /^id:([a-z][a-z0-9_-]{0,23}):([A-Za-z0-9._~+-]{1,96})$/.exec(text);
        if (match) {
            provider = aliases[match[1]] || match[1]; value = match[2];
        } else {
            match = /^imdb:((?:tt)?[0-9]{1,94})$/i.exec(text);
            if (match) {
                provider = "imdb";
                value = "tt" + match[1].replace(/^tt/i, "");
            } else {
                match = /^(?:kp|kinopoisk):([0-9]{1,12})$/i.exec(text);
                if (!match || Number(match[1]) <= 0) return null;
                provider = "kinopoisk"; value = String(Number(match[1]));
            }
        }
        if (provider === "imdb") {
            match = /^(?:tt)?([0-9]{1,94})$/i.exec(value);
            if (!match) return null;
            value = "tt" + match[1];
        } else if (provider === "kinopoisk") {
            if (!/^[0-9]{1,12}$/.test(value) || Number(value) <= 0) return null;
            value = String(Number(value));
        } else if (!/^[A-Za-z0-9._~+-]{1,96}$/.test(value)) return null;
        return { provider: provider, value: value, label: labels[provider] || provider.toUpperCase() };
    }
    function split(tags) {
        var categories = [], identifiers = [], seenCategories = Object.create(null),
            seenIdentifiers = Object.create(null);
        (Array.isArray(tags) ? tags : []).forEach(function (tag) {
            if (typeof tag !== "string" || !tag.trim()) return;
            var identifier = parse(tag);
            if (identifier) {
                var key = identifier.provider + ":" + identifier.value;
                if (!seenIdentifiers[key]) { seenIdentifiers[key] = true; identifiers.push(identifier); }
            } else {
                var categoryKey = tag.trim().toLocaleLowerCase();
                if (!seenCategories[categoryKey]) { seenCategories[categoryKey] = true; categories.push(tag.trim()); }
            }
        });
        return { categories: categories, identifiers: identifiers };
    }
    return { parse: parse, split: split };
}));
