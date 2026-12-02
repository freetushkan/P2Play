#!/usr/bin/env node
"use strict";
const assert = require("node:assert/strict");
const tags = require("../plugins/mediamesh/identifier-tags.js");
assert.deepEqual(tags.parse("id:imdb:tt0133093"), {provider:"imdb",value:"tt0133093",label:"IMDb"});
assert.deepEqual(tags.parse("id:kinopoisk:000301"), {provider:"kinopoisk",value:"301",label:"Kinopoisk"});
assert.deepEqual(tags.parse("id:tmdb:movie-42"), {provider:"tmdb",value:"movie-42",label:"TMDb"});
assert.equal(tags.parse("imdb:tt0133093").provider,"imdb");
assert.equal(tags.parse("kp:301").provider,"kinopoisk");
assert.deepEqual(tags.parse("id:imdb:tt12"),{provider:"imdb",value:"tt12",label:"IMDb"});
assert.equal(tags.parse("id:tmdb:bad value"),null);
assert.equal(tags.parse("id:tmdb:x:y"),null);
assert.equal(tags.parse("id:tmdb:"+"x".repeat(97)),null);
const split=tags.split(["Drama","id:imdb:tt0133093","kp:301","Sci-Fi","id:tmdb:movie-42","drama","id:kinopoisk:301"]);
assert.deepEqual(split.categories,["Drama","Sci-Fi"]);
assert.deepEqual(split.identifiers.map(x=>[x.provider,x.value]),[["imdb","tt0133093"],["kinopoisk","301"],["tmdb","movie-42"]]);
console.log("PASS MediaMesh Web-UI identifier tags");
