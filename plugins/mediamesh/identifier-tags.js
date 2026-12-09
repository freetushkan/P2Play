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
        var match = /^id:([a-z][a-z0-9_-]{0,23}):([A-Za-z0-9._~+-]{1,96})$/.exec(tag);
        if (!match) return null;
        var provider = aliases[match[1]] || match[1], value = match[2];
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
    function parseCategory(tag) {
        if (typeof tag !== "string" || tag.indexOf("category:") !== 0) return null;
        var value = tag.slice(9);
        if (!value || value.trim() !== value || value.length > 119) return null;
        for (var i = 0; i < value.length; i++) {
            var code = value.charCodeAt(i);
            if (code < 0x20 || code === 0x7f) return null;
        }
        return value;
    }
    function split(inputTags) {
        var tags = [], identifiers = [], seenTags = Object.create(null),
            seenIdentifiers = Object.create(null);
        (Array.isArray(inputTags) ? inputTags : []).forEach(function (tag) {
            if (typeof tag !== "string" || !tag.trim()) return;
            var identifier = parse(tag);
            if (identifier) {
                var key = identifier.provider + ":" + identifier.value;
                if (!seenIdentifiers[key]) { seenIdentifiers[key] = true; identifiers.push(identifier); }
            } else {
                var category = parseCategory(tag);
                if (category !== null) {
                    var tagKey = category.toLocaleLowerCase();
                    if (!seenTags[tagKey]) { seenTags[tagKey] = true; tags.push(category); }
                }
            }
        });
        return { tags: tags, identifiers: identifiers };
    }
    return { parse: parse, parseCategory: parseCategory, split: split };
}));
