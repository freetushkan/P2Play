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
            match = /^imdb:((?:tt)?[0-9]{7,12})$/i.exec(text);
            if (match) {
                provider = "imdb";
                value = "tt" + match[1].replace(/^tt/i, "").padStart(7, "0");
            } else {
                match = /^(?:kp|kinopoisk):([0-9]{1,12})$/i.exec(text);
                if (!match || Number(match[1]) <= 0) return null;
                provider = "kinopoisk"; value = String(Number(match[1]));
            }
        }
        if (provider === "imdb") {
            match = /^(?:tt)?([0-9]{7,12})$/i.exec(value);
            if (!match) return null;
            value = "tt" + match[1].padStart(7, "0");
        } else if (provider === "kinopoisk") {
            if (!/^[0-9]{1,12}$/.test(value) || Number(value) <= 0) return null;
            value = String(Number(value));
        } else if (!/^[A-Za-z0-9._~+-]{1,96}$/.test(value)) return null;
        return { provider: provider, value: value, label: labels[provider] || provider.toUpperCase() };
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
                var tagKey = tag.trim().toLocaleLowerCase();
                if (!seenTags[tagKey]) { seenTags[tagKey] = true; tags.push(tag.trim()); }
            }
        });
        return { tags: tags, identifiers: identifiers };
    }
    return { parse: parse, split: split };
}));

(function () {
"use strict";
var SILO=location.pathname.indexOf("/plugins/")===0, HOST=SILO?"Silo":"P2Play", base="/plugins/mediamesh", appPrefix="",session,busy=false,currentHash="",pageOffset=0,pageLimit=30,libraryRefreshTimer=null,libraryFilterTimer=null,libraryRequestSequence=0,libraryRestoreMark=null;
if(!SILO){var uiMarker=location.pathname.lastIndexOf("/ui");if(uiMarker>=0)appPrefix=location.pathname.slice(0,uiMarker);}
function appPath(path){return appPrefix+path;}
var locale={},language="en",theme="light",userKey="",authEpoch=0,selectedCatalogTags=[];
var posterManagementExpanded=false;
var $=function(id){return document.getElementById(id);};
function tr(value){return typeof value==="string"&&locale[value]?locale[value]:value;}
function catalogTagLabel(value){
 var key=String(value||"").trim().toLocaleLowerCase();
 var names={
  anime:"Anime",other:"Other",movie:"Movies",movies:"Movies",movieuhd:"Movies UHD","movies-uhd":"Movies UHD",
  series:"Series",cartoonmovie:"Cartoons",cartoonseries:"Cartoons",cartoons:"Cartoons",
  docmovie:"Documentaries",docseries:"Documentaries",documentaries:"Documentaries",
  tvshow:"TV",tv:"TV",music:"Music",
  musichiresreview:"Other music",musicmixed:"Other music",musicunknown:"Other music","music-other":"Other music",
  musiclossless:"Lossless music","music-lossless":"Lossless music",
  musiclossy:"Lossy music","music-lossy":"Lossy music"
 };
 return tr(names[key]||value);
}
var statusTimer=null;
var logRefreshTimer=null,logRequestInFlight=false;
function status(message,bad,timeout){var target=$("status");if(statusTimer!==null)clearTimeout(statusTimer);target.textContent=tr(message);target.className=bad?"visible error":"visible";target.setAttribute("aria-hidden","false");statusTimer=setTimeout(function(){target.classList.remove("visible");target.setAttribute("aria-hidden","true");statusTimer=null;},Number.isFinite(timeout)?Math.max(500,timeout):(bad?6500:2800));}
async function request(url,body,headers,method){
 var requestAuthEpoch=authEpoch;
 var opts={method:method||(body===undefined?"GET":"POST"),credentials:"same-origin",headers:{Accept:"application/json"},cache:"no-store"};
 if(body!==undefined){if(body instanceof FormData)opts.body=body;else{opts.headers["Content-Type"]="application/json";opts.body=JSON.stringify(body);}}
 Object.keys(headers||{}).forEach(function(k){opts.headers[k]=headers[k];});
 var res=await fetch(url,opts),data;
 if(res.status===204)return {};
 try{data=await res.json();}catch(_){throw new Error(HOST+tr(" returned an unreadable response."));}
 if(res.status===401&&!SILO){if(requestAuthEpoch===authEpoch)showLogin();throw new Error("Log in to this P2Play node.");}
 if(!res.ok)throw new Error(data.error||tr("Request failed (")+res.status+").");
 return data;
}
function api(path,body,method){return request(base+path,body,session?{"X-MediaMesh-CSRF":session.csrf}:{},method);}
function core(path,body,method){return request(appPath("/api/v1"+path),body,{},method);}
function native(path,body,method){return request(appPath("/api/v1"+path),body,{},method);}
var host=SILO?{
 session:function(){return api("/api/session");},
 search:function(q,tag){return api("/api/search?q="+encodeURIComponent(q)+"&tag="+encodeURIComponent(tag));},
 tags:function(){return api("/api/tags");},
 lists:function(){return api("/api/lists");},discover:function(){return api("/api/discover");},
 subscribe:function(pubkey){return api("/api/subscribe",{pubkey:pubkey});},
 refresh:function(pubkey){return api("/api/refresh",{pubkey:pubkey});},
 unsubscribe:function(pubkey){return api("/api/unsubscribe",{pubkey:pubkey});},
 getListPolicy:function(pubkey){return api("/api/list-policy?pubkey="+encodeURIComponent(pubkey));},
 saveListPolicy:function(pubkey,policy){return api("/api/list-policy",{pubkey:pubkey,shards:policy.shards,record_bytes:policy.record_bytes});},
 add:function(r){return api("/api/add",{hash:r.hash});},
 settings:function(body){return api("/api/settings",body);}
}:{
 session:async function(){var me=await native("/auth/me");return{rank:me.rank,csrf:"",can_admin:me.rank>=50,user:me.username};},
 search:async function(q,tag){var d=await core("/catalog/search?q="+encodeURIComponent(q)+"&tag="+encodeURIComponent(tag)+"&limit=50");return{results:(d.results||[]).map(function(r){return Object.assign({},r,{supported:true,tags:r.tags||[]});})};},
 tags:function(){return core("/catalog/tags");},
 lists:function(){return core("/lists");},discover:function(){return core("/lists/discover");},
 subscribe:async function(pubkey){
  var path="/lists/"+encodeURIComponent(pubkey.toLowerCase());
  await core(path+"/policy",{shards:window.MediaMeshListPolicy.defaultSubscriptionShards()},"POST");
  return core(path,{});
 },
 refresh:function(pubkey){return core("/lists/"+encodeURIComponent(pubkey.toLowerCase()),{});},
 unsubscribe:function(pubkey){return core("/lists/"+encodeURIComponent(pubkey.toLowerCase()),undefined,"DELETE");},
 getListPolicy:function(pubkey){return core("/lists/"+encodeURIComponent(pubkey.toLowerCase())+"/policy");},
 saveListPolicy:function(pubkey,policy){return core("/lists/"+encodeURIComponent(pubkey.toLowerCase())+"/policy",policy,"POST");},
 add:function(r){var link=r.torrs||(r.hash.length===64?"magnet:?xt=urn:btmh:1220"+r.hash:"magnet:?xt=urn:btih:"+r.hash);return native("/torrents",{link:link,title:r.title,marks:"",tags:r.tags||[]},"POST");}
};
function showLogin(){
 if(libraryRefreshTimer!==null){clearInterval(libraryRefreshTimer);libraryRefreshTimer=null;}
 authEpoch++;
 session=null;
 $("login-view").hidden=false;
 $("main-nav").hidden=true;
 $("account-menu-wrap").hidden=true;
 $("account-popover").hidden=true;
 $("account-menu-trigger").setAttribute("aria-expanded","false");
 $("add-open").hidden=true;
 $("settings-open").hidden=true;
 ["search","lists","library","server","logs","users","settings","preferences","continue"].forEach(function(x){var n=$(x+"-view");if(n)n.hidden=true;});
 stopLogRefresh();
 $("settings-modal").hidden=true;
 $("add-modal").hidden=true;
 if($("list-policy-modal"))$("list-policy-modal").hidden=true;
 syncModalState();
}
async function run(fn){if(busy)return;busy=true;document.body.setAttribute("aria-busy","true");try{await fn();}catch(e){status(e.message||"Request failed.",true);}finally{busy=false;document.body.removeAttribute("aria-busy");}}
function el(tag,value,cls){var n=document.createElement(tag);if(value!==undefined){n.textContent=tr(value);if(n.firstChild&&typeof value==="string")n.firstChild.__i18nSource=value;}if(cls)n.className=cls;return n;}
function buttonIcon(name){var paths={eye:"M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7zm10-3a3 3 0 1 0 0 6 3 3 0 0 0 0-6z","eye-off":"M3 3l18 18M10.6 10.6a2 2 0 0 0 2.8 2.8M9.9 5.2A10.5 10.5 0 0 1 12 5c6.4 0 10 7 10 7a18 18 0 0 1-3.1 3.8M6.2 6.2C3.5 8 2 12 2 12s3.6 7 10 7a10.5 10.5 0 0 0 4-.8",search:"M11 19a8 8 0 1 1 5.657-2.343L21 21",trash:"M3 6h18M8 6V4h8v2m3 0-1 14H6L5 6m4 4v7m6-7v7",play:"m8 5 12 7-12 7z",folder:"M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v10H3z",copy:"M8 8V5a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2h-3M5 8h9a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-9a2 2 0 0 1 2-2z",refresh:"M20 11a8 8 0 1 0 2 5M20 4v7h-7",plus:"M12 5v14m-7-7h14",user:"M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2m8-10a4 4 0 1 0 0-8 4 4 0 0 0 0 8",key:"M21 2l-2 2m-7.5 7.5a5 5 0 1 1-7.07 7.07 5 5 0 0 1 7.07-7.07zm0 0L17 6l3 3-2 2",check:"m5 12 4 4L19 6",rotate:"M3 12a9 9 0 1 0 2.64-6.36L3 8m0-5v5h5",info:"M12 16v-4m0-4h.01M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0", "chevron-down":"m6 9 6 6 6-6",bolt:"m13 2-3 9h7l-6 11 2-9H6z",external:"M14 3h7v7m-1-6-9 9M5 5h5m-5 5v9h9v-5",shield:"M12 22s8-4 8-11V5l-8-3-8 3v6c0 7 8 11 8 11z"};var d=paths[name];if(!d)return null;var ns="http://www.w3.org/2000/svg",svg=document.createElementNS(ns,"svg"),p=document.createElementNS(ns,"path");svg.setAttribute("viewBox","0 0 24 24");svg.setAttribute("class","button-icon");svg.setAttribute("aria-hidden","true");svg.setAttribute("focusable","false");p.setAttribute("d",d);svg.append(p);return svg;}
function button(label,fn,cls,icon){var b=el("button",label,cls);b.type="button";var icons={"Search":"search","Remove":"trash","Delete":"trash","Play":"play","Open":"external","Details / files":"folder","Copy stream link":"copy","Copy torrent stream link":"copy","Refresh":"refresh","Refresh files":"refresh","Reload":"refresh","Subscribe":"plus","Request refresh":"refresh","Add user":"user","Reset API token":"key","Reset password":"key","Reset progress":"rotate","Reset all progress":"rotate","Reset folder":"rotate","Mark watched":"eye","Mark unviewed":"eye-off","Mark all watched":"eye","Mark all unviewed":"eye-off","Mark folder watched":"eye","Wake torrent":"bolt","Set role":"shield"};var name=icon||icons[label]||(label.indexOf(tr("Add to "))===0?"plus":"");var svg=buttonIcon(name);if(svg)b.insertBefore(svg,b.firstChild);b.addEventListener("click",function(){run(function(){return fn(b);});});return b;}
function bytes(n){n=Number(n);if(!Number.isFinite(n)||n<0)return tr("Size unknown");if(n===0)return tr("0 B");var u=["B","KiB","MiB","GiB","TiB"],i=0;while(n>=1024&&i<u.length-1){n/=1024;i++;}return n.toFixed(i?1:0)+" "+u[i];}
function formatRate(value){var n=Number(value);if(!Number.isFinite(n)||n<0)return "—";var bits=n*8;if(bits<1000)return Math.round(bits)+" bit/s";var units=["kbit/s","Mbit/s","Gbit/s","Tbit/s"],i=-1;while(bits>=1000&&i<units.length-1){bits/=1000;i++;}return bits.toFixed(bits<10?2:1)+" "+units[i];}
function isActiveTorrent(item){var state=Number(item&&item.state);return Number.isInteger(state)&&state>=1&&state<=3;}
function ratingSummary(item){var parts=[];var imdb=Number(item&&item.imdb_rating),kp=Number(item&&item.kinopoisk_rating);if(Number.isFinite(imdb)&&imdb>0)parts.push("IMDb "+imdb.toFixed(1)+(Number(item.imdb_votes)>0?" ("+Number(item.imdb_votes).toLocaleString()+")":""));if(Number.isFinite(kp)&&kp>0)parts.push("KP "+kp.toFixed(2)+(Number(item.kinopoisk_votes)>0?" ("+Number(item.kinopoisk_votes).toLocaleString()+")":""));return parts.join(" · ");}
function renderRatingMetadata(item){var target=$("detail-metadata");if(!target)return;target.replaceChildren();var value=ratingSummary(item);if(value)target.append(el("p",value,"rating-line"));}
function formatDuration(seconds){
 var value=Number(seconds);if(!Number.isFinite(value)||value<0)value=0;
 var total=Math.floor(value),hours=Math.floor(total/3600),minutes=Math.floor((total%3600)/60),secs=total%60,parts=[];
 if(hours)parts.push(hours+" "+tr("h"));if(minutes)parts.push(minutes+" "+tr("min"));
 if(secs||!parts.length)parts.push(secs+" "+tr("s"));
 return parts.join(" ");
}
function catalogDisplayTitle(title){
 var value=String(title||"").replace(/\s*(?:\[[a-f0-9]{40,64}\]|\([a-f0-9]{40,64}\)|[·|]\s*[a-f0-9]{40,64})\s*$/i,"").trim();
 return /^[a-f0-9]{40,64}$/i.test(value)?"":value;
}
function compareTorrentFilesByIndex(a,b){
 var ai=Number(a&&a.index),bi=Number(b&&b.index);
 return Number.isFinite(ai)&&Number.isFinite(bi)?ai-bi:0;
}
var renderedResultSets={};
var tagSuggestionsLoaded=false,tagSuggestionsPromise=null,knownTagValues=[];
function tagSuggestionPanel(field){
 return $(field.id==="tag"?"tag-suggestions":"add-tag-suggestions");
}
function hideTagSuggestions(field){
 var panel=tagSuggestionPanel(field);
 if(panel){panel.hidden=true;panel.replaceChildren();}
 field.setAttribute("aria-expanded","false");
}
function renderTagSuggestions(field){
 var panel=tagSuggestionPanel(field);
 if(!panel||!tagSuggestionsLoaded)return;
 var query=String(field.value||"").trim().toLocaleLowerCase();
 var matches=knownTagValues.filter(function(value){
  return value.toLocaleLowerCase()!==query&&(!query||value.toLocaleLowerCase().indexOf(query)>=0);
 }).slice(0,12);
 panel.replaceChildren();
 if(!matches.length){hideTagSuggestions(field);return;}
 matches.forEach(function(value){
  var option=document.createElement("button");
  option.type="button";option.className="tag-suggestion";
  option.setAttribute("role","option");option.textContent=catalogTagLabel(value);
  option.addEventListener("pointerdown",function(e){e.preventDefault();});
  option.addEventListener("click",function(){
   field.value=value;field.dispatchEvent(new Event("input",{bubbles:true}));
   hideTagSuggestions(field);field.focus();
  });
  panel.append(option);
 });
 panel.hidden=false;field.setAttribute("aria-expanded","true");
}
async function loadTagSuggestions(){
 if(tagSuggestionsLoaded)return Promise.resolve();
 if(tagSuggestionsPromise)return tagSuggestionsPromise;
 tagSuggestionsPromise=host.tags().then(function(data){
  var values=Array.isArray(data&&data.tags)?data.tags:[],unique=new Map();
  values.forEach(function(raw){
   if(typeof raw!=="string")return;
   var value=raw.trim();
   if(!value||/^(?:id:|imdb:|kp:|kinopoisk:)/i.test(value))return;
   var split=window.MediaMeshIdentifierTags.split([value]);
   if(split.identifiers.length)return;
   unique.set(value.toLocaleLowerCase(),value);
  });
  knownTagValues=Array.from(unique.values()).sort(function(a,b){return a.localeCompare(b);});
  tagSuggestionsLoaded=true;
 }).catch(function(){/* Suggestions are optional; free text search remains available. */})
  .finally(function(){tagSuggestionsPromise=null;});
 return tagSuggestionsPromise;
}
["tag","add-tag"].forEach(function(id){
 var field=$(id);if(!field)return;
 field.setAttribute("aria-autocomplete","list");field.setAttribute("aria-expanded","false");
 field.addEventListener("focus",function(){
  loadTagSuggestions().then(function(){if(document.activeElement===field)renderTagSuggestions(field);});
 });
 field.addEventListener("input",function(){renderTagSuggestions(field);});
 field.addEventListener("keydown",function(e){if(e.key==="Escape")hideTagSuggestions(field);});
});
document.addEventListener("pointerdown",function(e){
 ["tag","add-tag"].forEach(function(id){
  var field=$(id),panel=field&&tagSuggestionPanel(field);
  if(field&&panel&&!field.parentElement.contains(e.target))hideTagSuggestions(field);
 });
});
async function searchCatalog(q,tag){
 var data=await host.search(q,tag),results=data.results||[],names=new Map();
 if(results.some(function(r){return r&&Array.isArray(r.lists)&&r.lists.length;})){
  try{
   var lists=await host.lists();
   if(Array.isArray(lists.lists))lists.lists.forEach(function(l){
    if(l&&typeof l.pubkey==="string"&&typeof l.name==="string"&&l.name.trim())names.set(l.pubkey,l.name);
   });
  }catch(_){} // Search remains usable with list keys if the name lookup fails.
 }
 return {results:results,names:names};
}
function renderResults(results,targetId,onPick,names){
 var resultId=targetId||"results";
 results=Array.isArray(results)?results.filter(function(r){return r&&typeof r==="object";}):[];
 names=names||new Map();
 renderedResultSets[resultId]={results:results,onPick:onPick,names:names};
 var target=$(resultId);target.replaceChildren();
 if(!results.length)target.append(el("p","No releases found.","empty"));
 results.forEach(function(r){
  var row=el("article",undefined,"row catalog-row"),copy=el("div",undefined,"row-copy");
  var title=el("span",r.title||r.hash||tr("Untitled"),"catalog-title");
  title.title=r.title||r.hash||"";
  var size=el("span",bytes(r.size),"catalog-size");size.title=tr("Torrent size");
  var chevron=el("span","⌄","catalog-chevron");chevron.setAttribute("aria-hidden","true");
  var disclosure=document.createElement("button");disclosure.type="button";
  disclosure.className="catalog-summary-toggle";disclosure.setAttribute("aria-expanded","false");
  disclosure.setAttribute("aria-label",tr("Expand torrent details"));
  disclosure.append(title,size,chevron);
  var details=el("div",undefined,"catalog-details");details.hidden=true;
  var tags=Array.isArray(r.tags)?r.tags.filter(function(x){return typeof x==="string"&&x;}):[];
  var splitTags=window.MediaMeshIdentifierTags.split(tags);
  var meta=bytes(r.size),files=Number(r.files);
  if(Number.isSafeInteger(files)&&files>0)meta+=" · "+tr("Files: ")+files;
  details.append(el("p",meta,"catalog-meta"));
  if(splitTags.tags.length)details.append(el("p",splitTags.tags.map(catalogTagLabel).join(", "),"catalog-tag-line"));
  if(splitTags.identifiers.length){
   var idLine=el("div",undefined,"catalog-identifiers");
   splitTags.identifiers.forEach(function(identifier){
    var chip=el("span",undefined,"catalog-identifier");
    chip.append(el("strong",tr(identifier.label)),document.createTextNode(identifier.value));
    idLine.append(chip);
   });
   details.append(idLine);
  }
  var sources=el("div",undefined,"catalog-sources");
  function badge(label,value,key){
   var chip=el("span",undefined,"catalog-source"),text=el("span");
   text.textContent=value;chip.append(el("strong",label),text);
   if(key)chip.title=key;sources.append(chip);
  }
  if(Array.isArray(r.lists))new Set(r.lists).forEach(function(key){
   if(typeof key==="string"&&/^[a-f0-9]{64}$/i.test(key))
    badge("List:",names.get(key)||key.slice(0,12)+"…",key);
  });
  if(typeof r.shard==="string"&&r.shard.trim())badge("Shard:",r.shard);
  if(sources.childElementCount)details.append(sources);
  if(r.hash)details.append(el("code",r.hash));
  if(!details.childElementCount)details.append(el("p","No additional catalog details available.","hint"));
  copy.append(disclosure,details);
  var action=onPick?button("Select",function(){onPick(r);},undefined,"check"):button(tr("Add to ")+HOST,async function(b){
   b.disabled=true;
   try{await host.add(r);}catch(e){b.disabled=false;throw e;}
   r.added=true;b.replaceChildren(buttonIcon("check"),document.createTextNode(tr("Added")));
   status(tr("Added to ")+HOST+".");
  },undefined,"plus");
  if(!onPick&&r.added){action.disabled=true;action.replaceChildren(buttonIcon("check"),document.createTextNode(tr("Added")));}
  row.append(copy,action);target.append(row);
  disclosure.addEventListener("click",function(){
   var expanded=disclosure.getAttribute("aria-expanded")==="true";
   disclosure.setAttribute("aria-expanded",String(!expanded));
   disclosure.setAttribute("aria-label",tr(expanded?"Expand torrent details":"Collapse torrent details"));
   details.hidden=expanded;row.classList.toggle("expanded",!expanded);
  });
 });
}
function renderLists(target,lists,discovery){
 target.replaceChildren();
 lists=Array.isArray(lists)?lists.filter(function(l){return l&&typeof l==="object";}):[];
 if(!lists.length)target.append(el("p",tr(discovery?"No public lists available.":"No lists subscribed."),"empty"));
 lists.forEach(function(l){
  var row=el("article",undefined,"row list-row"),copy=el("div",undefined,"row-copy");
  copy.append(el("h3",l.name||tr("Unnamed list")),
      el("p",l.description||tr("No description")),
      el("p",tr("Version ")+String(l.seq||0),"hint"));
  if(!discovery&&!SILO){
   var indexedRecords=Math.max(0,Number(l.records)||0),totalRecords=Number(l.total_records);
   var recordSummary=tr("Indexed records: ")+indexedRecords.toLocaleString();
   if(Number.isSafeInteger(totalRecords)&&totalRecords>=0)recordSummary+=" / "+totalRecords.toLocaleString();
   copy.append(el("p",recordSummary,"hint"));
   var net=l.net&&typeof l.net==="object"?l.net:{};
   var selectedFiles=Number(net.selected_record_files),presentFiles=Number(net.present_record_files);
   if(Number.isSafeInteger(selectedFiles)&&selectedFiles>0){
    var selectedBytes=Math.max(0,Number(net.selected_record_bytes)||0),presentBytes=Math.max(0,Number(net.present_record_bytes)||0);
    copy.append(el("p",tr("Selected record files: ")+presentFiles+"/"+selectedFiles+" · "+bytes(presentBytes)+" / "+bytes(selectedBytes),"hint"));
   }else if(Number(net.record_files)>0){
    copy.append(el("p",tr("No record shards selected."),"hint"));
   }
   if(net.records_ready===false)copy.append(el("p",tr("Selected shards are not fully downloaded; search excludes incomplete shards."),"hint"));
   if(typeof net.error==="string"&&net.error)copy.append(el("p",tr("Mesh error: ")+net.error,"hint"));
  }
  var count=window.MediaMeshListPolicy.holdersIncludingLocal(l.holders, !discovery);
  copy.append(el("p",tr("Nodes with a copy: ")+count,"hint"));
  copy.append(el("code",l.pubkey||""));
  row.append(copy);
  if(session&&session.can_admin){
   var actions=el("div",undefined,"list-actions");
   if(discovery){
    actions.append(button(tr("Subscribe"),async function(){
     await host.subscribe(l.pubkey); await loadLists(); status("Subscription requested.");
    },undefined,"plus"));
   }else{
    actions.append(button(tr(SILO?"Request refresh":"Refresh list"),async function(){
     await host.refresh(l.pubkey); await loadLists(); status("Refresh requested.");
    },undefined,"refresh"));
    actions.append(button(tr("Configure"),function(){
     return openListPolicy(l.pubkey,l.name||tr("Unnamed list"));
    },undefined,"settings"));
    actions.append(button(tr("Unsubscribe"),async function(){
     var accepted=await showDialog({kind:"confirm",title:"Unsubscribe?",message:"This removes the list and its locally downloaded catalog data from this node.",acceptLabel:"Unsubscribe"});
     if(!accepted)return;
     await host.unsubscribe(l.pubkey); await loadLists(); status("Unsubscribed.");
    },"danger","trash"));
   }
   row.append(actions);
  }
  target.append(row);
 });
}
async function loadLists(){
 var responses=await Promise.all([host.lists(),host.discover()]);
 var merged=window.MediaMeshListPolicy.mergeListSets(
  responses[0]&&responses[0].lists,responses[1]&&responses[1].lists);
 renderLists($("lists"),merged.subscribed,false);
 renderLists($("discover"),merged.available,true);
}
var activeListPolicyKey="",activeListPolicyRequested=[],activeListPolicyFiles=[];
function policyShardNames(){
 return window.MediaMeshListPolicy.shardsFromPlan(activeListPolicyFiles,activeListPolicyRequested);
}
function renderListPolicyShards(){
 $("list-policy-all").checked=window.MediaMeshListPolicy.allShardsRequested(activeListPolicyRequested);
 var target=$("list-policy-shards"); target.replaceChildren();
 var names=policyShardNames();
 if(!names.length){target.append(el("p",tr("No record shards are available yet."),"empty"));return;}
 names.forEach(function(name){
  var label=el("label",undefined,"checkbox policy-shard");
  var input=document.createElement("input"); input.type="checkbox";
  input.checked=window.MediaMeshListPolicy.shardRequested(activeListPolicyRequested,name);
  input.addEventListener("change",function(){
   activeListPolicyRequested=window.MediaMeshListPolicy.toggleShardSelection(activeListPolicyRequested,name);
   renderListPolicyShards();
  });
  var shardFiles=activeListPolicyFiles.filter(function(file){return file&&file.kind==="records"&&file.shard===name;});
  var shardBytes=shardFiles.reduce(function(sum,file){return sum+Math.max(0,Number(file.bytes)||0);},0);
  var shardPresent=shardFiles.reduce(function(sum,file){return sum+(file.present?Math.max(0,Number(file.bytes)||0):0);},0);
  var shardReady=shardFiles.length>0&&shardFiles.every(function(file){return file.present===true;});
  var shardStatus=!window.MediaMeshListPolicy.shardRequested(activeListPolicyRequested,name)?"Not selected":
   shardFiles.some(function(file){return file.selected===false;})?"Over budget":shardReady?"Ready":"Downloading";
  var detail=el("span",shardFiles.length?bytes(shardPresent)+" / "+bytes(shardBytes)+" · "+tr(shardStatus):"","hint");
  label.append(input,document.createTextNode(catalogTagLabel(name)),detail); target.append(label);
 });
}
function closeListPolicy(){
 activeListPolicyKey=""; activeListPolicyRequested=[]; activeListPolicyFiles=[];
 closeModal("list-policy-modal");
}
async function openListPolicy(pubkey,name){
 var data=await host.getListPolicy(pubkey),policy=data&&data.policy||{};
 activeListPolicyKey=pubkey;
 activeListPolicyRequested=Array.isArray(policy.shards)?policy.shards.slice():[];
 activeListPolicyFiles=Array.isArray(data.files)?data.files.slice():[];
 $("list-policy-title").textContent=tr("Configure list policy")+": "+name;
 var mib=Math.max(0,Math.min(16384,Math.round(Number(policy.record_bytes||0)/1048576)));
 $("list-policy-record-budget").value=String(Math.round(mib/64)*64);
 $("list-policy-record-budget-value").textContent=$("list-policy-record-budget").value+" MiB";
 renderListPolicyShards(); openModal("list-policy-modal"); $("list-policy-close").focus();
}
async function saveListPolicy(){
 if(!activeListPolicyKey)return;
 var mib=Math.max(0,Math.min(16384,Number($("list-policy-record-budget").value)||0));
 await host.saveListPolicy(activeListPolicyKey,{record_bytes:Math.round(mib*1048576),shards:activeListPolicyRequested});
 closeListPolicy(); await loadLists(); status("List policy saved.");
}
var activeMainView="library";
function showView(view){
 $("login-view").hidden=true;
 $("main-nav").hidden=false;
 var main=view==="search"||view==="library"||view==="continue";
 if(main)activeMainView=view;
 ["library","continue","search"].forEach(function(x){var n=$(x+"-view");if(n)n.hidden=x!==view;});
 var pane=view==="preferences"?"preferences-view":view+"-view";
 ["preferences-view","lists-view","server-view","logs-view","users-view","settings-view"].forEach(function(id){var n=$(id);if(n)n.hidden=main||id!==pane;});
 if(view==="logs")configureLogRefresh();else stopLogRefresh();
 $("settings-modal").hidden=main;
 if(!main){document.querySelectorAll("[data-settings-view]").forEach(function(b){b.classList.toggle("active",b.dataset.settingsView===view);});}
 document.querySelectorAll("[data-view]").forEach(function(b){b.setAttribute("aria-pressed",String(b.dataset.view===view));});
 syncModalState();
}
document.querySelectorAll("[data-view]").forEach(function(b){b.addEventListener("click",function(){run(async function(){if(!session)return;var v=b.dataset.view;showView(v);if(v==="lists")await loadLists();else if(v==="library")await loadLibrary();else if(v==="continue")await loadContinue();else if(v==="server")await loadServer();else if(v==="users")await loadUsers();else if(v==="settings")await loadConnection();});});});
async function loadConnection(){var cfg=await host.settings();$("daemon-url").value=cfg.url;$("daemon-token").value="";$("clear-token").checked=false;$("token-state").textContent=tr(cfg.token_configured?"Token configured.":"No token configured.");}
function libraryFilterStorageKey(){return "p2play.libraryFilters."+userKey;}
function saveLibraryFilterState(){
 if(SILO||!userKey)return;
 var disclosure=$("library-filter-disclosure");
 var state={
  query:$("library-query").value,
  mark:libraryRestoreMark!==null?libraryRestoreMark:$("library-mark").value,
  sort:$("library-sort").value,
  order:$("library-order").value,
  expanded:!!(disclosure&&disclosure.open)
 };
 try{localStorage.setItem(libraryFilterStorageKey(),JSON.stringify(state));}catch(_){}
}
function restoreLibraryFilterState(){
 if(SILO||!userKey)return;
 var saved={};
 try{saved=JSON.parse(localStorage.getItem(libraryFilterStorageKey())||"{}");}catch(_){}
 if(typeof saved.query==="string")$("library-query").value=saved.query.slice(0,512);
 if(["date","title","size"].indexOf(saved.sort)>=0)$("library-sort").value=saved.sort;
 if(["asc","desc"].indexOf(saved.order)>=0)$("library-order").value=saved.order;
 libraryRestoreMark=typeof saved.mark==="string"&&saved.mark?saved.mark:null;
 var disclosure=$("library-filter-disclosure");
 if(disclosure&&typeof saved.expanded==="boolean")disclosure.open=saved.expanded;
}
function markOptions(values,preferredValue){
 var s=$("library-mark"),old=typeof preferredValue==="string"?preferredValue:s.value;
 s.replaceChildren();
 var safe=Array.isArray(values)?values.filter(function(x){return typeof x==="string"&&x.length>0;}):[];
 [["","All tags"],["none","Untagged"]].concat(safe.map(function(x){return[x,x];})).forEach(function(x){var o=el("option",x[1]);o.value=x[0];s.append(o);});
 s.value=Array.from(s.options).some(function(o){return o.value===old;})?old:"";
 return s.value;
}
function coverUrl(hash){return appPath("/api/v1/torrents/"+encodeURIComponent(hash)+"/cover");}
function coverThumb(item){var src=item.poster&&item.poster.indexOf(appPath("/api/v1/torrents/"))===0?item.poster:(item.cover?coverUrl(item.hash):"");if(!src)return el("div",undefined,"cover-placeholder");var img=el("img",undefined,"cover-thumb");img.src=src;img.alt="";img.loading="lazy";return img;}
function marksText(value){
 if(Array.isArray(value))return value.filter(function(x){return typeof x==="string"&&x.trim();}).join(", ");
 return typeof value==="string"?value:"";
}
function marksFromText(value){
 var seen=Object.create(null),out=[];
 String(value==null?"":value).split(",").forEach(function(part){
  var mark=part.trim();if(!mark)return;
  var key=mark.toLocaleLowerCase();if(seen[key])return;
  seen[key]=true;out.push(mark);
 });
 return out;
}
function saveLibraryField(item,key,value,restore){
 value=String(value==null?"":value).trim();
 var isMarks=key==="marks",previous=isMarks?marksText(item[key]):String(item[key]||"");
 var next=isMarks?marksFromText(value):value;
 var unchanged=isMarks?JSON.stringify(next)===JSON.stringify(Array.isArray(item[key])?item[key]:marksFromText(previous)):value===previous;
 if(unchanged){if(restore)restore(previous);return;}
 var patch={};patch[key]=next;
 native("/torrents/"+encodeURIComponent(item.hash),patch,"PUT").then(function(){
  item[key]=next;
  if(isMarks){status("Changes saved.");return loadLibrary();}
  if(restore)restore(value);status("Changes saved.");
 }).catch(function(e){if(restore)restore(previous);status(e.message||"Could not save changes.",true);});
}
function editTorrentTitle(item,heading){
 var input=el("input",undefined,"title-editor");input.type="text";input.maxLength=512;input.value=item.title||"";
 input.setAttribute("aria-label",tr("Torrent title"));heading.replaceWith(input);input.focus();input.select();
 var cancelled=false,done=false;
 function finish(){
  if(done)return;done=true;var value=cancelled?String(item.title||""):input.value;
  var next=el("h3",value||"Untitled torrent","torrent-title");next.tabIndex=0;next.setAttribute("role","button");next.title=tr("Click to edit");
  next.addEventListener("click",function(){editTorrentTitle(item,next);});
  next.addEventListener("keydown",function(e){if(e.key==="Enter"||e.key===" "){e.preventDefault();editTorrentTitle(item,next);}});
  input.replaceWith(next);if(!cancelled)saveLibraryField(item,"title",value,function(saved){next.textContent=saved||"Untitled torrent";});
 }
 input.addEventListener("keydown",function(e){if(e.key==="Enter"){e.preventDefault();input.blur();}else if(e.key==="Escape"){cancelled=true;input.blur();}});
 input.addEventListener("blur",finish,{once:true});
}
function openAddModal(){
 $("add-form-panel").hidden=false;
 $("add-search-panel").hidden=true;
 $("library-add-form").reset();selectedCatalogTags=[];$("add-modal-title").textContent=tr("Add a torrent");
 var resetSuggestions=$("library-imdb-suggestions"),resetChoice=el("option","Choose a result");resetChoice.value="";resetSuggestions.replaceChildren(resetChoice);resetSuggestions.value="";resetSuggestions.hidden=true;
 var resetField=resetSuggestions.closest("label");if(resetField)resetField.hidden=true;
 openModal("add-modal");
 $("library-link").focus();
}
function renderLibrary(items){
 var target=$("library-rows");target.replaceChildren();
 items=Array.isArray(items)?items.filter(function(item){return item&&typeof item==="object"&&!Array.isArray(item);}):[];
 if(!items.length){
  var empty=el("div",undefined,"empty library-empty");
  empty.append(el("p","Library is empty. Add a magnet or .torrent file above."));
  empty.append(button("Add torrent",openAddModal,"primary","plus"));
  target.append(empty);return;
 }
 items.forEach(function(item){
  var row=el("article",undefined,"row library-row"),copy=el("div",undefined,"row-copy");row.append(coverThumb(item));
  var title=el("h3",item.title||"Untitled torrent","torrent-title");title.tabIndex=0;title.setAttribute("role","button");title.title=tr("Click to edit");
  title.addEventListener("click",function(){editTorrentTitle(item,title);});
  title.addEventListener("keydown",function(e){if(e.key==="Enter"||e.key===" "){e.preventDefault();editTorrentTitle(item,title);}});
  var meta=el("p",undefined,"hint");
  if(isActiveTorrent(item)){
   var dot=el("span",undefined,"torrent-active-dot");
   dot.setAttribute("role","img");dot.setAttribute("aria-label",tr("Active torrent"));dot.title=tr("Active torrent");
   meta.append(dot);
  }
  meta.append(document.createTextNode(bytes(item.size)+" · "+tr("Files: ")+Number(item.file_count||0)));
  var rating=ratingSummary(item);if(rating)meta.append(document.createTextNode(" · "+rating));
  copy.append(title,meta);
  var currentMarks=marksText(item.marks);
  var mark=el("input",undefined,"mark-editor");mark.type="text";mark.maxLength=8192;mark.dataset.rawValue=currentMarks;mark.value=currentMarks;mark.placeholder=tr("Comma-separated marks");mark.title=currentMarks;mark.setAttribute("aria-label",tr("Tags")+": "+currentMarks);
  mark.addEventListener("focus",function(){mark.value=mark.dataset.rawValue||"";});
  mark.addEventListener("keydown",function(e){if(e.key==="Enter"){e.preventDefault();mark.blur();}});
  mark.addEventListener("blur",function(){saveLibraryField(item,"marks",mark.value,function(value){mark.dataset.rawValue=value;mark.value=value;mark.title=value;mark.setAttribute("aria-label",tr("Tags")+": "+value);});});
  copy.append(mark);row.append(copy);
  var actions=el("div",undefined,"library-actions");
  actions.append(button("Remove",async function(){
   if(!await showDialog({kind:"confirm",title:"Remove torrent?",message:"Remove this torrent from the library?",acceptLabel:"Remove"}))return;
   await native("/torrents/"+encodeURIComponent(item.hash),undefined,"DELETE");status("Torrent removed.");await loadLibrary();
  },"danger"),button("Details / files",function(){return openDetails(item.hash);}));
  row.append(actions);target.append(row);
 });
}
async function loadLibrary(){
  var requestId=++libraryRequestSequence;
  var restoringMark=libraryRestoreMark!==null;
  var mark=restoringMark?"":$("library-mark").value;
  var d=await native("/library/torrents?q="+encodeURIComponent($("library-query").value)+"&mark="+encodeURIComponent(mark)+"&sort="+$("library-sort").value+"&order="+$("library-order").value+"&offset="+pageOffset+"&limit="+pageLimit);
  if(requestId!==libraryRequestSequence)return;
  if(!d||typeof d!=="object")throw new Error("P2Play returned an invalid library response.");
  var preferredMark=restoringMark?libraryRestoreMark:$("library-mark").value;
  var selectedMark=markOptions(d.marks||d.categories,preferredMark);
  if(restoringMark){
   libraryRestoreMark=null;
   saveLibraryFilterState();
   if(selectedMark&&selectedMark===preferredMark)return loadLibrary();
  }
  var items=Array.isArray(d.items)?d.items:[];renderLibrary(items);
  var filtered=Number.isFinite(Number(d.total))?Math.max(0,Number(d.total)):items.length;
  var overall=Number.isFinite(Number(d.total_all))?Math.max(filtered,Number(d.total_all)):filtered;
  $("library-filter-count").textContent="("+filtered+"/"+overall+")";
  var pages=Math.max(1,Math.ceil(filtered/pageLimit));
  $("library-page").textContent=tr("Page ")+(Math.floor(pageOffset/pageLimit)+1)+" / "+pages+" · "+filtered+tr(" items");
  $("library-pager").hidden=pages<=1;$("library-prev").disabled=pageOffset===0;$("library-next").disabled=pageOffset+pageLimit>=filtered;
 }
function configureLibraryRefresh(){
 if(libraryRefreshTimer!==null){clearInterval(libraryRefreshTimer);libraryRefreshTimer=null;}
 var selector=$("library-refresh-interval");
 if(!selector||SILO)return;
 if(!SILO&&userKey){
  try{localStorage.setItem("p2play.libraryRefresh."+userKey,selector.value);}catch(_){}
 }
 var seconds=Number(selector.value);
 if(!Number.isFinite(seconds)||seconds<=0)return;
 libraryRefreshTimer=setInterval(function(){
  if(!session||activeMainView!=="library"||document.visibilityState==="hidden"||!$("torrent-detail").hidden)return;
  run(loadLibrary);
 },seconds*1000);
}
function canEnlargePoster(image){return !!image&&image.naturalWidth*image.naturalHeight>=120000&&Math.max(image.naturalWidth,image.naturalHeight)>=400;}
function setPosterManagementExpanded(expanded){
 var isAdmin=!!session&&Number(session.rank)>=50;
 posterManagementExpanded=!!expanded&&isAdmin;
 var panel=$("detail-poster-admin"),toggle=$("detail-poster-toggle"),label=$("detail-poster-toggle-label");
 if(panel)panel.hidden=!posterManagementExpanded;
 if(toggle){
  toggle.hidden=!isAdmin;
  toggle.setAttribute("aria-expanded",String(posterManagementExpanded));
  toggle.setAttribute("aria-label",tr(posterManagementExpanded?"Hide poster controls":"Manage poster"));
 }
 if(label)label.textContent=tr(posterManagementExpanded?"Hide poster controls":"Manage poster");
}

async function loadDetailCover(hash){var img=$("detail-cover-image"),note=$("detail-cover-source"),remove=$("detail-cover-delete"),adminPanel=$("detail-poster-admin"),toggle=$("detail-poster-toggle"),isAdmin=!!session&&Number(session.rank)>=50;img.hidden=true;img.removeAttribute("src");img.classList.remove("clickable-poster");note.textContent=tr("No cover available.");if(remove)remove.hidden=true;if(adminPanel)adminPanel.hidden=!isAdmin||!posterManagementExpanded;if(toggle){toggle.hidden=!isAdmin;toggle.setAttribute("aria-expanded",String(isAdmin&&posterManagementExpanded));}try{var d=await native("/torrents/"+encodeURIComponent(hash));var t=d.torrent||{};renderRatingMetadata(t);if(remove)remove.hidden=!d.can_delete_poster;if(t.poster&&t.poster.indexOf(appPath("/api/v1/torrents/"))===0){img.src=t.poster;img.hidden=false;note.textContent=tr("Custom poster");}else if(t.cover){img.src=coverUrl(hash);img.hidden=false;note.textContent=tr("Automatic poster");}else if(t.poster){note.textContent=tr("Poster URL: ")+t.poster;}else{note.textContent=tr("No cover available.");}if(!img.hidden){img.onload=function(){img.classList.toggle("clickable-poster",canEnlargePoster(img));};if(img.complete)img.classList.toggle("clickable-poster",canEnlargePoster(img));}return t;}catch(e){note.textContent=e.message;return null;}}
function setDetailPoster(){return run(async function(){if(!currentHash)throw new Error("Select a torrent first.");if(!session||Number(session.rank)<50)throw new Error("Administrator rank is required to set a shared poster.");var file=$("detail-poster-file").files[0],url=$("detail-poster-url").value.trim();if(!!file===!!url)throw new Error("Choose either an image file or a poster URL.");if(file){if(!file.size)throw new Error("The selected poster file is empty.");if(file.size>2*1024*1024)throw new Error("Poster image must not exceed 2 MiB.");var form=new FormData();form.append("poster_file",file,file.name);await native("/torrents/"+encodeURIComponent(currentHash)+"/poster",form,"POST");}else{if(!/^https?:\/\//i.test(url))throw new Error("Poster URL must start with http:// or https://.");await native("/torrents/"+encodeURIComponent(currentHash)+"/poster",{url:url},"POST");}$("detail-poster-form").reset();await loadDetailCover(currentHash);await loadLibrary();status("Torrent poster updated.");});}
function openPosterPreview(source){if(!canEnlargePoster(source)||!source.src)return;var modal=$("poster-preview-modal"),image=$("poster-preview-image");image.src=source.currentSrc||source.src;image.alt=source.alt||tr("Poster preview");modal.hidden=false;syncModalState();$("poster-preview-close").focus();}
function closePosterPreview(){var modal=$("poster-preview-modal");if(modal.hidden)return;modal.hidden=true;$("poster-preview-image").removeAttribute("src");syncModalState();}
function deleteDetailPoster(){return run(async function(){if(!currentHash)return;if(!await showDialog({kind:"confirm",title:"Delete poster?",message:"Remove the current poster and its cached image? You can search automatically again afterwards.",acceptLabel:"Delete"}))return;await native("/torrents/"+encodeURIComponent(currentHash)+"/poster",undefined,"DELETE");await loadDetailCover(currentHash);await loadLibrary();status("Poster deleted.");});}
async function waitForProviderMetadata(hash,before,beforeRatings){
 var until=Date.now()+90000,updated=false;
 while(Date.now()<until){
  await new Promise(function(resolve){setTimeout(resolve,1500);});
  if(currentHash!==hash)return false;
  var torrent=await loadDetailCover(hash);
  if(torrent&&(Number(torrent.metadata_updated)>before||ratingSummary(torrent)!==beforeRatings)){
   updated=true;break;
  }
 }
 if(currentHash===hash)await loadLibrary();
 return updated;
}
function refreshDetailCover(){return run(async function(){
 var before=0,beforeRatings="";
 try{var current=await native("/torrents/"+encodeURIComponent(currentHash));var currentTorrent=current.torrent||{};before=Number(currentTorrent.metadata_updated)||0;beforeRatings=ratingSummary(currentTorrent);}catch(_){}
 await native("/torrents/"+encodeURIComponent(currentHash)+"/metadata",{},"POST");
 status("Looking up posters from provider IDs…");
 var updated=await waitForProviderMetadata(currentHash,before,beforeRatings);
 status(updated?"Automatic poster lookup completed.":"Metadata lookup finished without new provider data.");
});}
function populateProviderEditor(torrent){
 var tags=Array.isArray(torrent&&torrent.tags)?torrent.tags:[];
 var identifiers=window.MediaMeshIdentifierTags.split(tags).identifiers;
 $("detail-original-title").value=String(torrent&&torrent.original_title||"");
 $("detail-imdb-id").value="";$("detail-kinopoisk-id").value="";
 identifiers.forEach(function(id){
  if(id.provider==="imdb")$("detail-imdb-id").value=id.value;
  else if(id.provider==="kinopoisk")$("detail-kinopoisk-id").value=id.value;
 });
 var select=$("detail-imdb-suggestions"),placeholder=el("option","Choose a result");
 placeholder.value="";select.replaceChildren(placeholder);select.value="";select.hidden=true;
 var field=select.closest("label");if(field)field.hidden=true;
}
async function findImdbSuggestions(titleFieldId,selectId,targetFieldId){
 var title=$(titleFieldId).value.trim();
 if(title.length<2)throw new Error("Enter the original title first.");
 var data=await native("/metadata/suggest",{title:title},"POST"),select=$(selectId),placeholder=el("option","Choose a result");
 placeholder.value="";select.replaceChildren(placeholder);
 var results=Array.isArray(data.results)?data.results:[];
 results.forEach(function(result){
  var label=result.title+(result.year?" ("+result.year+")":"")+" · "+result.id;
  var option=el("option",label);option.value=result.id;select.append(option);
 });
 var field=select.closest("label");
 select.value="";select.hidden=results.length===0;
 if(field)field.hidden=results.length===0;
 if(targetFieldId)$(targetFieldId).focus();
 status(results.length+" IMDb matches.");
}
async function saveProviderMetadata(hash){
 var imdb=$("detail-imdb-id").value.trim(),kp=$("detail-kinopoisk-id").value.trim();
 if(imdb&&!/^tt[0-9]+$/i.test(imdb))throw new Error("IMDb ID must start with tt and contain digits only.");
 if(kp&&(!/^[0-9]+$/.test(kp)||Number(kp)<=0))throw new Error("Kinopoisk ID must contain positive digits only.");
 var current=await native("/torrents/"+encodeURIComponent(hash)),torrent=current.torrent||{};
 var before=Number(torrent.metadata_updated)||0,beforeRatings=ratingSummary(torrent);
 var previousIds=(Array.isArray(torrent.tags)?torrent.tags:[]).filter(function(tag){
  var parsed=window.MediaMeshIdentifierTags.parse(tag);
  return parsed&&(parsed.provider==="imdb"||parsed.provider==="kinopoisk");
 }).sort();
 var tags=(Array.isArray(torrent.tags)?torrent.tags:[]).filter(function(tag){
  var parsed=window.MediaMeshIdentifierTags.parse(tag);
  return !parsed||(parsed.provider!=="imdb"&&parsed.provider!=="kinopoisk");
 });
 if(imdb)tags.push("id:imdb:"+imdb.toLowerCase());
 if(kp)tags.push("id:kinopoisk:"+String(Number(kp)));
 tags=Array.from(new Set(tags));
 var nextIds=tags.filter(function(tag){
  var parsed=window.MediaMeshIdentifierTags.parse(tag);
  return parsed&&(parsed.provider==="imdb"||parsed.provider==="kinopoisk");
 }).sort();
 var providerIdsChanged=previousIds.join("\n")!==nextIds.join("\n");
 await native("/torrents/"+encodeURIComponent(hash),{
  tags:tags,original_title:$("detail-original-title").value.trim()
 },"PUT");
 var refreshed=await loadDetailCover(hash);populateProviderEditor(refreshed||{tags:tags,original_title:$("detail-original-title").value.trim()});
 await loadLibrary();
 status("Provider IDs saved. Ratings and automatic poster lookup are updating in the background.");
 if(providerIdsChanged&&nextIds.length){
  waitForProviderMetadata(hash,before,beforeRatings).then(function(updated){
   if(updated&&currentHash===hash)status("Metadata updated.");
  }).catch(function(error){status(error.message||"Metadata refresh failed.",true);});
 }
}
async function openDetails(hash){
 currentHash=hash;setPosterManagementExpanded(false);showView("library");$("torrent-detail").hidden=false;
 $("detail-heading").textContent=tr("Torrent details");
 $("detail-summary").replaceChildren();
 var libraryTorrent=await loadDetailCover(hash);
 var displayTitle=String(libraryTorrent&&libraryTorrent.title||"").trim();
 $("detail-heading").textContent=displayTitle||tr("Torrent details");
 populateProviderEditor(libraryTorrent||{});
 $("torrent-files").replaceChildren(el("p","Loading file list…","hint"));
 $("torrent-player").hidden=true;
 var d=await native("/torrents/"+encodeURIComponent(hash)),detail=d.details||{};
 var summary=$("detail-summary");
 summary.append(el("p",tr("Infohash")+": "+hash,"hint"));
 [
  ["state_text","State","text"],
  ["download_speed","Download speed","rate"],
  ["upload_speed","Upload speed","rate"],
  ["total_wanted","Size","bytes"],
  ["total_wanted_done","Downloaded","bytes"]
 ].forEach(function(row){
  var value=detail[row[0]];
  if(value===undefined||value===null||value==="")return;
  if(row[2]==="rate")value=formatRate(value);
  else if(row[2]==="bytes")value=bytes(value);
  summary.append(el("p",tr(row[1])+": "+value));
 });
 var actions=$("torrent-actions");
 actions.replaceChildren(button("Copy torrent stream link",async function(){
  var x=await native("/torrents/"+encodeURIComponent(hash)+"/share",{},"POST");
  var link=location.origin+x.url;
  if(navigator.clipboard&&navigator.clipboard.writeText)await navigator.clipboard.writeText(link);
  else{var input=document.createElement("textarea");input.value=link;document.body.append(input);input.select();document.execCommand("copy");input.remove();}
  status("Torrent stream link copied.");
 }),button("Mark all watched",async function(){
  await native("/torrents/"+encodeURIComponent(hash)+"/viewed",{viewed:true},"PUT");await loadFiles();status("All files marked watched.");
 }),button("Mark all unviewed",async function(){
  await native("/torrents/"+encodeURIComponent(hash)+"/viewed",{viewed:false},"PUT");await loadFiles();status("All files marked unviewed.");
 }),button("Reset all progress",async function(){
  if(!await showDialog({kind:"confirm",title:"Reset playback progress?",message:"Reset all watched marks and playback positions for this torrent?",acceptLabel:"Reset"}))return;
  await native("/torrents/"+encodeURIComponent(hash)+"/progress",undefined,"DELETE");await loadFiles();
 },"danger"),button("Wake torrent",async function(){
  await native("/torrents/"+encodeURIComponent(hash)+"/wake",{},"POST");status("Torrent activated.");
 }));
 loadFiles();loadDiagnostics();
}
function folderButtons(hash,path){var box=el("div",undefined,"file-actions");box.append(button("Mark folder watched",async function(){await native("/torrents/"+encodeURIComponent(hash)+"/folders/viewed",{path:path,viewed:true},"PUT");await loadFiles();}),button("Reset folder",async function(){if(!await showDialog({kind:"confirm",title:"Reset folder progress?",message:"Reset playback progress for "+path+"?",acceptLabel:"Reset"}))return;await native("/torrents/"+encodeURIComponent(hash)+"/folders/progress?path="+encodeURIComponent(path),undefined,"DELETE");await loadFiles();},"danger"));return box;}
async function loadFiles(){
 if(!currentHash)return;
 var target=$("torrent-files"),data;
 try{data=await native("/torrents/"+encodeURIComponent(currentHash)+"/files?wait=5");}
 catch(e){target.replaceChildren(el("p",tr("File list not available yet: ")+e.message,"hint"));status(e.message,true);return;}
 target.replaceChildren();
 var files=(Array.isArray(data.files)?data.files:[]).slice().sort(compareTorrentFilesByIndex),progress=data.file_progress||[],viewed=data.viewed_files||[];
 if(!files.length){target.append(el("p","No file metadata available yet. Wake the torrent and refresh.","empty"));return;}
 var folders={};
 files.forEach(function(file){
  var parts=String(file.path||"").split("/"),prefix="";
  if(parts.length>1)for(var i=0;i<parts.length-1;i++){prefix=prefix?(prefix+"/"+parts[i]):parts[i];folders[prefix]=true;}
 });
 Object.keys(folders).sort().forEach(function(path){
  var row=el("article",undefined,"row file-row folder-row"),copy=el("div",undefined,"row-copy");
  copy.append(el("strong",path),el("p",tr("Folder · ")+tr("Files: ")+files.filter(function(f){return f.path.indexOf(path+"/")===0;}).length,"hint"));
  row.append(copy,folderButtons(currentHash,path));target.append(row);
 });
 function trackText(track){
  var values=[];
  if(track.codec)values.push(track.codec);
  if(track.width>0&&track.height>0)values.push(track.width+"×"+track.height);
  if(track.fps>0)values.push(Number(track.fps).toFixed(2)+" fps");
  if(track.channels>0)values.push(track.channels+" ch");
  if(track.sample_rate>0)values.push(Math.round(track.sample_rate/1000)+" kHz");
  if(track.bit_rate>0)values.push(Math.round(track.bit_rate/1000)+" kb/s");
  if(track.language)values.push(track.language);
  if(track.title)values.push(track.title);
  return values.join(" · ");
 }
 function renderMedia(row,result,file){
  var box=row.querySelector(".file-extra-media");
  box.replaceChildren();
  var media=result&&result.media;
  if(!media){box.append(el("p","No media data yet. Choose Get data to scan this file.","hint"));return;}
  if(media.format)box.append(el("p",tr("Format")+": "+media.format,"file-media-line"));
  if(Number(media.duration)>0)box.append(el("p",tr("Duration")+": "+formatDuration(media.duration),"file-media-line"));
  [["videos","Video"],["audios","Audio"],["subtitles","Subtitles"]].forEach(function(pair){
   var tracks=Array.isArray(media[pair[0]])?media[pair[0]]:[];
   tracks.forEach(function(track,index){
    var description=trackText(track);
    if(description)box.append(el("p",tr(pair[1])+(tracks.length>1?" "+(index+1):"")+": "+description,"file-media-line"));
   });
  });
  var cover=result.cover_url||"";
  if(result.cover&&cover){
   var img=document.createElement("img");
   img.className="file-media-cover";img.loading="lazy";img.alt=tr("Embedded cover");
   img.src=cover.charAt(0)==="/"?appPath(cover):cover;
   img.addEventListener("load",function(){img.classList.toggle("clickable-poster",canEnlargePoster(img));});
   img.addEventListener("click",function(){openPosterPreview(img);});
   box.append(img);
   if(result.can_set_poster&&session&&Number(session.rank)>=50){
    box.append(button(tr("Set as torrent poster"),async function(){
     await native("/torrents/"+encodeURIComponent(currentHash)+"/files/"+file.index+"/poster",{}, "POST");
     await loadDetailCover(currentHash);
     await loadLibrary();
     status("File cover set as torrent poster.");
    },"secondary"));
   }
  }else if(!result.cover){
   box.append(el("p","No embedded cover found.","hint"));
  }
 }
 async function requestMedia(row,file,method){
  var endpoint="/torrents/"+encodeURIComponent(currentHash)+"/files/"+file.index+"/metadata";
  try{
   var result=await native(endpoint,method==="POST"?{}:undefined,method);
   row.dataset.mediaLoaded="1";renderMedia(row,result,file);
   return true;
  }catch(e){
   row.dataset.mediaLoaded=method==="GET"?"0":"1";
   var box=row.querySelector(".file-extra-media");
   box.replaceChildren(el("p",e.message.indexOf("404")>=0?"No media data yet. Choose Get data to scan this file.":e.message,"hint"));
   if(method==="POST")status(e.message,true);
   return false;
  }
 }
 files.forEach(function(file){
  var current=progress.find(function(x){return x.index===file.index;})||{};
  var isViewed=viewed.indexOf(file.index)>=0||!!current.viewed;
  var row=el("article",undefined,"row file-row file-row-compact");
  row.classList.toggle("file-viewed",isViewed);
  var summary=el("div",undefined,"file-summary");
  var toggle=document.createElement("button");
  toggle.type="button";toggle.className="file-summary-toggle";
  toggle.setAttribute("aria-expanded","false");
  var ordinal=el("span",String(Number(file.index)+1),"file-ordinal");
  var displayName=String(file.path||tr("Untitled file")).split("/").pop();
  var name=el("strong",displayName||tr("Untitled file"),"file-summary-name");
  name.title=String(file.path||"");
  var size=el("span",bytes(file.length),"file-summary-size");
  var chevron=el("span","⌄","file-chevron");chevron.setAttribute("aria-hidden","true");
  toggle.append(ordinal,name,size,chevron);
  summary.append(toggle);
  var compactActions=el("div",undefined,"file-actions file-summary-actions");
  function iconAction(label,fn,icon,extraClass){
   var b=button(label,fn,"icon-only "+(extraClass||""),icon);
   b.title=tr(label);b.setAttribute("aria-label",tr(label));return b;
  }
  var play=function(){var v=$("torrent-player");v.src=appPath("/api/v1/torrents/"+encodeURIComponent(currentHash)+"/files/"+file.index+"/stream");v.hidden=false;v.play().catch(function(){status("Press Play to start the stream.");});};
  var copy=async function(){var x=await native("/torrents/"+encodeURIComponent(currentHash)+"/files/"+file.index+"/share",{},"POST");var link=location.origin+x.url;if(navigator.clipboard&&navigator.clipboard.writeText)await navigator.clipboard.writeText(link);else{var input=document.createElement("textarea");input.value=link;document.body.append(input);input.select();document.execCommand("copy");input.remove();}status("Stream link copied.");};
  var mark=async function(){await native("/torrents/"+encodeURIComponent(currentHash)+"/files/"+file.index+"/viewed",{viewed:!isViewed},"PUT");await loadFiles();};
  var reset=async function(){await native("/torrents/"+encodeURIComponent(currentHash)+"/files/"+file.index+"/progress",undefined,"DELETE");await loadFiles();};
  compactActions.append(iconAction("Play",play,"play"),iconAction("Copy stream link",copy,"copy"),
                        iconAction(isViewed?"Mark unviewed":"Mark watched",mark,isViewed?"eye-off":"eye"),
                        iconAction("Reset progress",reset,"rotate"));
  summary.append(compactActions);
  var extra=el("div",undefined,"file-extra");extra.hidden=true;
  var extraGrid=el("div",undefined,"file-extra-grid");
  var left=el("div",undefined,"file-extra-left");
  left.append(el("p",tr(isViewed?"Watched":"Not watched"),"file-viewed-state"));
  if(file.path)left.append(el("p",file.path,"file-path-full"));
  if(current.position>0||current.duration>0)
   left.append(el("p",formatDuration(current.position||0)+" / "+formatDuration(current.duration||0),"hint"));
  var mediaBox=el("div",undefined,"file-extra-media");
  mediaBox.append(el("p","No media data loaded yet.","hint"));
  left.append(mediaBox);
  var right=el("div",undefined,"file-extra-actions");
  right.append(button("Get data",function(){return requestMedia(row,file,"POST");},"secondary","info"),
               button("Play",play),button("Copy stream link",copy),
               button(isViewed?"Mark unviewed":"Mark watched",mark,undefined,isViewed?"eye-off":"eye"),
               button("Reset progress",reset,"danger"));
  extraGrid.append(left,right);extra.append(extraGrid);
  row.append(summary,extra);target.append(row);
  toggle.addEventListener("click",function(){
   var expanded=toggle.getAttribute("aria-expanded")==="true";
   toggle.setAttribute("aria-expanded",String(!expanded));
   extra.hidden=expanded;row.classList.toggle("expanded",!expanded);
   if(!expanded&&row.dataset.mediaLoaded!=="1")requestMedia(row,file,"GET");
  });
 });
}

async function loadDiagnostics(){var results=await Promise.allSettled([native("/torrents/"+encodeURIComponent(currentHash)+"/cache"),native("/torrents/"+encodeURIComponent(currentHash)+"/peers")]);$("torrent-cache").textContent=results[0].status==="fulfilled"?JSON.stringify(results[0].value,null,2):results[0].reason.message;var p=$("torrent-peers");p.replaceChildren();if(results[1].status!=="fulfilled"){p.append(el("p",results[1].reason.message,"hint"));return;}var peers=results[1].value.peers||[];if(!peers.length)p.append(el("p","No connected peers.","empty"));peers.forEach(function(peer){p.append(el("p",peer.address+" · "+(peer.client||"Unknown client")+" · "+Math.round(peer.progress*100)+"% · ↓ "+formatRate(peer.download_speed)+" · ↑ "+formatRate(peer.upload_speed)));});}
async function loadContinue(){var d=await native("/history"),t=$("continue-rows");t.replaceChildren();var list=d.history||[];if(!list.length)t.append(el("p","Nothing to resume yet.","empty"));list.forEach(function(x){var row=el("article",undefined,"row"),copy=el("div",undefined,"row-copy");copy.append(el("h3",x.title||x.hash),el("p",x.file_name+" · "+formatDuration(x.position||0)+" / "+formatDuration(x.duration||0),"hint"));row.append(copy,button("Open",function(){showView("library");return openDetails(x.hash);}));t.append(row);});}
const settingFields={CacheSize:"setting-cache",CacheTtlDays:"setting-cache-ttl",DiskCacheSize:"setting-disk-cache-size",DiskCacheEnabled:"setting-disk-cache-enabled",CoverMode:"setting-cover-mode",CoverFiles:"setting-cover-files",CoverEmbedded:"setting-cover-embedded",CoverProbe:"setting-cover-probe",ReaderReadAHead:"setting-readahead",PreloadCache:"setting-preload",TorrentDisconnectTimeout:"setting-disconnect",ConnectionsLimit:"setting-connections",DownloadRateLimit:"setting-download",UploadRateLimit:"setting-upload",PeersListenPort:"setting-port",TorrentsSavePath:"setting-savepath",P2PDhtBootstrap:"setting-bootstrap",UseDisk:"setting-disk",DisableUpload:"setting-no-upload",DisableTCP:"setting-no-tcp",DisableUTP:"setting-no-utp",DisablePEX:"setting-no-pex",DisableDHT:"setting-no-dht",EnableLPD:"setting-lsd",EnableIPv6:"setting-ipv6",LPDIPv6:"setting-lsd-ipv6",ForceEncrypt:"setting-force-encrypt",AllowPrivateDhtNodes:"setting-private-dht",DisableMeshDirectory:"setting-no-mesh",DisableUPNP:"setting-no-upnp"};
async function loadServer(){var d=await native("/settings"),s=d.settings;Object.keys(settingFields).forEach(function(k){var n=$(settingFields[k]);if(n.type==="checkbox")n.checked=!!s[k];else if(k==="CacheSize")n.value=Math.round(s[k]/1048576);else if(k==="DiskCacheSize"){n.value=Math.round(s[k]/1073741824);$("setting-disk-cache-size-value").textContent=n.value+" GiB";}else if(k==="DownloadRateLimit"||k==="UploadRateLimit")n.value=(Number(s[k]||0)*8192/1000000).toFixed(2);else n.value=s[k]===undefined?"":s[k];});
var proxy=s.PublisherProxy||{};
$("setting-proxy-enabled").checked=!!proxy.Enabled;
$("setting-proxy-host").value=proxy.Host||"";
$("setting-proxy-port").value=proxy.Port||1080;
$("setting-proxy-username").value="";
$("setting-proxy-password").value="";
$("setting-proxy-clear-credentials").checked=false;
$("setting-proxy-credentials-note").textContent=proxy.CredentialsSet?"Proxy credentials are configured. Leave both credential fields empty to keep them.":"No proxy credentials are saved.";
$("setting-readahead-value").textContent=$("setting-readahead").value+"%";
$("setting-preload-value").textContent=$("setting-preload").value+"%";
var stats=await native("/system/stats");$("server-stats").replaceChildren();[["Version",stats.version],["Uptime",formatDuration(stats.uptime_sec)],["Active sessions",stats.stats.active_sessions],["Active readers",stats.stats.active_readers],["RAM cache",bytes(stats.stats.cache_bytes==null?0:stats.stats.cache_bytes)+" / "+bytes(stats.stats.cache_capacity)],["Cached pieces",stats.stats.cache_pieces],["Disk cache",bytes(stats.stats.disk_cache_bytes)+" / "+bytes(stats.stats.disk_cache_capacity)]].forEach(function(x){var c=el("div",undefined,"stat");c.append(el("strong",String(x[1])),el("span",x[0]));$("server-stats").append(c);});}
function stopLogRefresh(){
 if(logRefreshTimer!==null){clearInterval(logRefreshTimer);logRefreshTimer=null;}
}
function configureLogRefresh(){
 stopLogRefresh();
 var control=$("logs-refresh-interval");
 if(!control)return;
 var seconds=Number(control.value);
 $("logs-refresh-state").textContent=seconds>0
  ? tr("Auto refresh every")+" "+seconds+" "+tr(seconds===1?"second":"seconds")
  : tr("Auto refresh is off");
 if(seconds>0){
  logRefreshTimer=setInterval(function(){
   if(!$("logs-view").hidden)loadLogs();
  },seconds*1000);
 }
}
async function loadLogs(){
 if(logRequestInFlight||$("logs-view").hidden)return;
 logRequestInFlight=true;
 var target=$("logs-content");
 var wasAtBottom=target.textContent.trim()===""||
  target.scrollHeight-target.scrollTop-target.clientHeight<48;
 try{
  var data=await native("/system/log");
  $("logs-file-path").textContent=data.path||tr("Log file path is not available");
  target.textContent=typeof data.content==="string"?data.content:"";
  if(wasAtBottom)target.scrollTop=target.scrollHeight;
  $("logs-refresh-state").textContent=Number($("logs-refresh-interval").value)>0
   ? tr("Last updated")+": "+new Date().toLocaleTimeString()
   : tr("Auto refresh is off")+" · "+tr("Last updated")+": "+new Date().toLocaleTimeString();
 }catch(error){
  $("logs-refresh-state").textContent=(error&&error.message)||tr("Could not load the log file");
 }finally{
  logRequestInFlight=false;
 }
}

$("server-form").addEventListener("submit",function(e){e.preventDefault();run(async function(){var v={};Object.keys(settingFields).forEach(function(k){var n=$(settingFields[k]);if(n.type==="checkbox")v[k]=n.checked;else if(k==="DownloadRateLimit"||k==="UploadRateLimit")v[k]=Math.round(Number(n.value)*1000000/8192);else if(n.type==="number"||n.type==="range")v[k]=Number(n.value);else v[k]=n.value;});v.CacheSize*=1048576;v.DiskCacheSize*=1073741824;
var proxy={Enabled:$("setting-proxy-enabled").checked,Host:$("setting-proxy-host").value.trim(),Port:Number($("setting-proxy-port").value)};
var proxyUser=$("setting-proxy-username").value,proxyPassword=$("setting-proxy-password").value,clearCredentials=$("setting-proxy-clear-credentials").checked;
if((proxyUser&&!proxyPassword)||(!proxyUser&&proxyPassword)){status("Enter both proxy username and password, or leave both empty.");return;}
if(clearCredentials&&(proxyUser||proxyPassword)){status("Clear credentials or enter a new pair, not both.");return;}
if(clearCredentials){proxy.Username="";proxy.Password="";}else if(proxyUser&&proxyPassword){proxy.Username=proxyUser;proxy.Password=proxyPassword;}
v.PublisherProxy=proxy;
var d=await native("/settings",{settings:v},"PUT");
$("setting-proxy-password").value="";
$("setting-proxy-username").value="";
$("setting-proxy-clear-credentials").checked=false;
$("server-restart-note").hidden=!d.restart_required;
status(d.restart_required?"Settings saved. Restart required for network transport changes.":"Server settings saved and applied.");
await loadServer();
});});
async function loadUsers(){
 var d=await native("/users"),t=$("users-rows");t.replaceChildren();
 (d.users||[]).forEach(function(u){
  var row=el("article",undefined,"row user-row"),copy=el("div",undefined,"row-copy");
  copy.append(el("h3",u.username),el("p",tr(u.rank>=100?"Owner":u.rank>=50?"Administrator":"User")+" · "+tr(u.is_banned?"Banned":"Active"),"hint"));
  var actions=el("div",undefined,"user-actions"),canManage=u.id!=="owner"&&session.rank>u.rank;
  if(canManage){
   var role=document.createElement("select");[[10,"User"],[50,"Administrator"]].forEach(function(x){var o=el("option",x[1]);o.value=x[0];role.append(o);});role.value=u.rank;
   actions.append(role,button("Set role",async function(){await native("/users/"+encodeURIComponent(u.id)+"/rank",{rank:Number(role.value)},"POST");await loadUsers();}),button(u.is_banned?"Unban":"Ban",async function(){await native("/users/"+encodeURIComponent(u.id),{banned:!u.is_banned},"PUT");await loadUsers();}),button("Reset password",async function(){var p=await showDialog({kind:"prompt",title:"Reset password",message:tr("Set a new password for ")+u.username+".",inputLabel:"New password",inputType:"password",required:true,acceptLabel:"Save"});if(p===null)return;await native("/users/"+encodeURIComponent(u.id),{password:p},"PUT");status("Password changed.");}),button("Delete",async function(){if(!await showDialog({kind:"confirm",title:"Delete user?",message:tr("Delete user ")+u.username+"?",acceptLabel:"Delete"}))return;await native("/users/"+encodeURIComponent(u.id),undefined,"DELETE");await loadUsers();},"danger"));
  }
  if(canManage||session.user===u.username){
   actions.append(button("Reset API token",async function(){if(!await showDialog({kind:"confirm",title:"Reset API token?",message:"Existing stream links will stop working. Continue?",acceptLabel:"Reset"}))return;var x=await native("/users/"+encodeURIComponent(u.id)+"/regenerate-token",{},"POST");await showDialog({kind:"notice",title:"New API token",message:"Copy this token now. It will only be shown once.",secret:x.token,acceptLabel:"Close"});status("API token reset.");}));
  }
  row.append(copy,actions);t.append(row);
 });
}$("user-add-form").addEventListener("submit",function(e){e.preventDefault();run(async function(){var d=await native("/users",{username:$("new-user-name").value.trim(),password:$("new-user-password").value,rank:Number($("new-user-rank").value)},"POST");$("user-add-form").reset();status(tr("Created user ")+d.username+".");await loadUsers();});});
$("library-add-form").addEventListener("submit",function(e){e.preventDefault();run(async function(){var link=$("library-link").value.trim(),file=$("library-file").files[0],posterUrl=$("library-poster-url").value.trim(),posterFile=$("library-poster-file").files[0],imdb=$("library-imdb-id").value.trim(),kp=$("library-kinopoisk-id").value.trim();if(!!link===!!file)throw new Error("Choose exactly one magnet/link or one .torrent file.");if(file&&!file.size)throw new Error("The selected file is empty.");if(posterUrl&&posterFile)throw new Error("Choose either a poster URL or an image file.");if(posterFile&&!posterFile.size)throw new Error("The selected poster file is empty.");var tags=selectedCatalogTags.filter(function(tag){var id=window.MediaMeshIdentifierTags.parse(tag);return !id||(id.provider!=="imdb"&&id.provider!=="kinopoisk");});if(imdb){if(!/^tt[0-9]+$/i.test(imdb))throw new Error("IMDb ID must start with tt and contain digits only.");tags.push("id:imdb:"+imdb.toLowerCase());}if(kp){if(!/^[0-9]{1,12}$/.test(kp)||Number(kp)<=0)throw new Error("Kinopoisk ID must be a positive number.");tags.push("id:kinopoisk:"+String(Number(kp)));}tags=Array.from(new Set(tags));var form=new FormData();if(file)form.append("file",file,file.name);else form.append("link",link);form.append("title",$("library-title").value.trim());form.append("original_title",$("library-original-title").value.trim());form.append("marks",$("library-new-mark").value.trim());if(tags.length)form.append("tags",JSON.stringify(tags));if(posterFile)form.append("poster_file",posterFile,posterFile.name);else if(posterUrl)form.append("poster_url",posterUrl);await native("/torrents",form,"POST");selectedCatalogTags=[];$("library-add-form").reset();closeModal("add-modal");await loadLibrary();status("Torrent added; provider metadata will be updated in the background.");});});
$("library-import-form").addEventListener("submit",function(e){e.preventDefault();run(async function(){var f=$("library-import-file").files[0];if(!f)throw new Error("Choose a .torrs file.");var form=new FormData();form.append("file",f,f.name);var d=await native("/library/import",form,"POST");$("library-import-form").reset();await loadLibrary();status(tr("Import complete: ")+d.added+tr(" added, ")+d.skipped+tr(" already present, ")+d.rejected+tr(" rejected."));});});
function scheduleLibraryFilterApply(delay){
  pageOffset=0;
  saveLibraryFilterState();
  if(libraryFilterTimer!==null)clearTimeout(libraryFilterTimer);
  ++libraryRequestSequence;
  libraryFilterTimer=setTimeout(function(){
   libraryFilterTimer=null;
   loadLibrary().catch(function(e){status(e.message||"Could not filter the library.",true);});
  },delay);
 }
 $("library-query").addEventListener("input",function(){scheduleLibraryFilterApply(280);});
 ["library-mark","library-sort","library-order"].forEach(function(id){
  $(id).addEventListener("change",function(){scheduleLibraryFilterApply(0);});
 });
 $("library-filter-form").addEventListener("submit",function(e){e.preventDefault();scheduleLibraryFilterApply(0);});
 $("library-filter-disclosure").addEventListener("toggle",saveLibraryFilterState);
 $("library-refresh-interval").addEventListener("change",configureLibraryRefresh);
 $("library-prev").addEventListener("click",function(){pageOffset=Math.max(0,pageOffset-pageLimit);run(loadLibrary);});
 $("library-next").addEventListener("click",function(){pageOffset+=pageLimit;run(loadLibrary);});
$("detail-poster-toggle").addEventListener("click",function(){setPosterManagementExpanded(!posterManagementExpanded);});
$("detail-cover-refresh").addEventListener("click",function(){refreshDetailCover();});
$("detail-cover-delete").addEventListener("click",function(){deleteDetailPoster();});
$("detail-poster-form").addEventListener("submit",function(event){event.preventDefault();setDetailPoster();});
$("detail-cover-image").addEventListener("click",function(){openPosterPreview(this);});
$("poster-preview-close").addEventListener("click",closePosterPreview);
$("poster-preview-modal").addEventListener("click",function(event){if(event.target===this)closePosterPreview();});
document.addEventListener("keydown",function(event){if(event.key==="Escape"&&!$("poster-preview-modal").hidden)closePosterPreview();});
$("detail-provider-save").addEventListener("click",function(){run(function(){return saveProviderMetadata(currentHash);});});
$("detail-find-imdb").addEventListener("click",function(){run(function(){return findImdbSuggestions("detail-original-title","detail-imdb-suggestions","detail-imdb-id");});});
$("detail-imdb-suggestions").addEventListener("change",function(){if(/^tt[0-9]+$/i.test(this.value))$("detail-imdb-id").value=this.value.toLowerCase();});
$("library-find-imdb").addEventListener("click",function(){run(function(){return findImdbSuggestions("library-original-title","library-imdb-suggestions","library-imdb-id");});});
$("library-imdb-suggestions").addEventListener("change",function(){if(/^tt[0-9]+$/i.test(this.value))$("library-imdb-id").value=this.value.toLowerCase();});
$("detail-close").addEventListener("click",function(){$("torrent-detail").hidden=true;$("torrent-player").pause();$("torrent-player").removeAttribute("src");});$("files-refresh").addEventListener("click",function(){loadFiles();});$("cache-refresh").addEventListener("click",function(){loadDiagnostics();});$("peers-refresh").addEventListener("click",function(){loadDiagnostics();});
["continue-refresh","server-refresh","users-refresh"].forEach(function(id){$(id).addEventListener("click",function(){run(id==="continue-refresh"?loadContinue:id==="server-refresh"?loadServer:loadUsers);});});
$("logs-refresh").addEventListener("click",function(){loadLogs();});
$("logs-refresh-interval").addEventListener("change",function(){
 try{localStorage.setItem("p2play.logRefresh."+userKey,this.value);}catch(_){}
 configureLogRefresh();
 if(Number(this.value)>0)loadLogs();
});
$("search-form").addEventListener("submit",function(e){e.preventDefault();run(async function(){var d=await searchCatalog($("query").value,$("tag").value);renderResults(d.results||[],"results",undefined,d.names);status((d.results||[]).length+" "+tr(" releases found."));});});
$("reload-lists").addEventListener("click",function(){run(loadLists);});$("subscribe-form").addEventListener("submit",function(e){e.preventDefault();run(async function(){await host.subscribe($("pubkey").value.trim());await loadLists();status("Subscription requested.");});});
$("list-policy-close").addEventListener("click",closeListPolicy);
$("list-policy-cancel").addEventListener("click",closeListPolicy);
$("list-policy-all").addEventListener("change",function(){activeListPolicyRequested=window.MediaMeshListPolicy.toggleAllShards(activeListPolicyRequested);renderListPolicyShards();});
$("list-policy-record-budget").addEventListener("input",function(){$("list-policy-record-budget-value").textContent=this.value+" MiB";});
$("list-policy-save").addEventListener("click",function(){run(saveListPolicy);});
$("settings-form").addEventListener("submit",function(e){e.preventDefault();run(async function(){var token=$("daemon-token").value;$("daemon-token").value="";await host.settings({url:$("daemon-url").value.trim(),token:token,clear_token:$("clear-token").checked});await loadConnection();status("Connection saved.");});});
$("login-form").addEventListener("submit",function(e){e.preventDefault();run(async function(){await request(appPath("/api/v1/auth/login"),{username:$("username").value.trim(),password:$("password").value});authEpoch++;$("password").value="";await start();});});
$("logout").addEventListener("click",function(){run(async function(){await request(appPath("/api/v1/auth/logout"),{});showLogin();});});
var dialogResolve=null;
function closeDialog(result){
 if(!dialogResolve)return;
 var resolve=dialogResolve;dialogResolve=null;closeModal("dialog-modal");resolve(result);
}
function showDialog(options){
 options=options||{};
 return new Promise(function(resolve){
  dialogResolve=resolve;
  var kind=options.kind||"notice",inputWrap=$("dialog-input-wrap"),secretWrap=$("dialog-secret-wrap");
  $("dialog-title").textContent=tr(options.title||"Notice");
  $("dialog-message").textContent=tr(options.message||"");$("dialog-message").hidden=!options.message;
  inputWrap.hidden=kind!=="prompt";secretWrap.hidden=!options.secret;
  $("dialog-input-label").textContent=tr(options.inputLabel||"Value");
  $("dialog-input").value=options.initialValue||"";$("dialog-input").type=options.inputType||"text";$("dialog-input").required=!!options.required;
  $("dialog-secret").value=options.secret||"";$("dialog-secret-label").textContent=tr(options.secretLabel||"Token");
  $("dialog-cancel").hidden=kind==="notice";$("dialog-accept").textContent=tr(options.acceptLabel||(kind==="confirm"?"Confirm":kind==="prompt"?"Save":"OK"));
  $("dialog-cancel").textContent=tr(options.cancelLabel||"Cancel");
  openModal("dialog-modal");
  if(kind==="prompt"){setTimeout(function(){$("dialog-input").focus();$("dialog-input").select();},0);}else if(options.secret){setTimeout(function(){$("dialog-secret").focus();$("dialog-secret").select();},0);}else $("dialog-accept").focus();
 });
}
function syncModalState(){
 var opened=!$("add-modal").hidden||!$("settings-modal").hidden||!$("dialog-modal").hidden||!$("list-policy-modal").hidden||!$("poster-preview-modal").hidden;
 document.body.classList.toggle("modal-open",opened);
}
function openModal(id){$(id).hidden=false;syncModalState();}
function closeModal(id){$(id).hidden=true;syncModalState();}
function closeAccountMenu(){$("account-popover").hidden=true;$("account-menu-trigger").setAttribute("aria-expanded","false");}
function openAccountMenu(){$("account-popover").hidden=false;$("account-menu-trigger").setAttribute("aria-expanded","true");}
function applyTheme(){
 document.documentElement.dataset.theme=theme;
 var icons={
  light:'<circle cx="12" cy="12" r="4"></circle><path d="M12 2v2m0 16v2M4.93 4.93l1.42 1.42m11.3 11.3 1.42 1.42M2 12h2m16 0h2M4.93 19.07l1.42-1.42m11.3-11.3 1.42-1.42"></path>',
  dark:'<path d="M20.5 14.2A8.5 8.5 0 0 1 9.8 3.5 8.5 8.5 0 1 0 20.5 14.2Z"></path>',
  auto:'<rect x="3" y="4" width="18" height="13" rx="2"></rect><path d="M8 21h8m-4-4v4"></path>'
 };
 var label=tr("Theme")+": "+tr(theme==="auto"?"Auto":theme==="dark"?"Dark":"Light");
 $("theme-icon").innerHTML=icons[theme]||icons.light;
 $("theme-toggle").setAttribute("aria-label",label);$("theme-toggle").title=label;
}
function localizeStatic(){
 document.documentElement.lang=language;
 document.querySelectorAll("body *").forEach(function(node){
  Array.from(node.childNodes).forEach(function(child){
   if(child.nodeType!==3||!child.nodeValue.trim())return;
   if(child.__i18nSource===undefined)child.__i18nSource=child.nodeValue.trim();
   var source=typeof child.nodeValue==="string"?child.nodeValue:"";
   var value=tr(child.__i18nSource),leading=(source.match(/^\s*/)||[""])[0],trailing=(source.match(/\s*$/)||[""])[0];
   child.nodeValue=leading+value+trailing;
  });
  ["placeholder","title","aria-label"].forEach(function(attr){
   if(!node.hasAttribute||!node.hasAttribute(attr))return;
   var key="__i18n_"+attr;
   if(node[key]===undefined)node[key]=node.getAttribute(attr);
   node.setAttribute(attr,tr(node[key]));
  });
 });
}
async function loadLocale(){
 try{
  var response=await fetch((SILO?base:appPath("/ui"))+"/lang/"+language+".json",{credentials:"same-origin",cache:"no-store"});
  if(!response.ok)throw new Error("translation file unavailable");
  locale=await response.json();
 }catch(_){locale={};}
 localizeStatic();
 applyTheme();
 $("language-select").value=language;
}
async function loadPreferences(){
 var values={language:"en",theme:"light"};
 if(SILO){
  try{values=Object.assign(values,JSON.parse(localStorage.getItem("p2play.ui."+userKey)||"{}"));}catch(_){}
 }else{
  try{var data=await native("/preferences");values=Object.assign(values,data.preferences||{});}catch(_){}
 }
 language=values.language==="ru"?"ru":"en";
 theme=values.theme==="dark"||values.theme==="auto"?values.theme:"light";
 applyTheme();
}
async function savePreference(name,value){
 if(SILO){
  var current={};try{current=JSON.parse(localStorage.getItem("p2play.ui."+userKey)||"{}");}catch(_){}
  current[name]=value;localStorage.setItem("p2play.ui."+userKey,JSON.stringify(current));
 }else{
  var payload={};payload[name]=value;
  await native("/preferences",payload,"PUT");
 }
}
async function setLanguage(next){
 language=next==="ru"?"ru":"en";
 await loadLocale();
 await savePreference("language",language);
 Object.keys(renderedResultSets).forEach(function(id){
  var saved=renderedResultSets[id];
  if($(id))renderResults(saved.results,id,saved.onPick,saved.names);
 });
 if(!SILO){await loadLibrary();await loadContinue();}
 if(!$("settings-modal").hidden){
  var selected=document.querySelector("[data-settings-view].active");
  if(selected){
   var view=selected.dataset.settingsView;
   if(view==="lists")await loadLists();
   else if(view==="server")await loadServer();
   else if(view==="users")await loadUsers();
   else if(view==="settings")await loadConnection();
  }
 }
 if(currentHash&&$("torrent-detail")&&!$("torrent-detail").hidden&&typeof loadDetailCover==="function")await loadDetailCover(currentHash);
 status("Language saved.");
}
async function setTheme(next){
 theme=next==="dark"||next==="auto"?next:"light";
 applyTheme();await savePreference("theme",theme);status("Theme saved.");
}
async function toggleTheme(){
 var modes=["light","dark","auto"],index=modes.indexOf(theme);
 await setTheme(modes[(index+1)%modes.length]);
}
function selectCatalogResult(record){
 var link=record.torrs||(record.hash.length===64?"magnet:?xt=urn:btmh:1220"+record.hash:"magnet:?xt=urn:btih:"+record.hash);
 $("library-link").value=link;
 var displayTitle=catalogDisplayTitle(record.title);$("library-title").value=displayTitle;$("add-modal-title").textContent=displayTitle||tr("Add a torrent");
 var tags=Array.isArray(record.tags)?record.tags.filter(function(x){return typeof x==="string";}):[];
 selectedCatalogTags=tags.slice();
 var split=window.MediaMeshIdentifierTags.split(tags),catalogTags=split.tags;
 $("library-new-mark").value=catalogTags.length?catalogTags[0]:"";
 $("library-imdb-id").value="";$("library-kinopoisk-id").value="";
 split.identifiers.forEach(function(id){if(id.provider==="imdb")$("library-imdb-id").value=id.value;else if(id.provider==="kinopoisk")$("library-kinopoisk-id").value=id.value;});
 $("add-search-panel").hidden=true;
 $("add-form-panel").hidden=false;
 $("library-link").focus();
 status("Release selected. Review details and add it.");
}
async function start(){
 var current=await host.session();
 var initialLoadError="";
 session=current;
 userKey=String(session.user||"user");
 if(!SILO)restoreLibraryFilterState();
 document.querySelectorAll(".silo-only").forEach(function(n){n.hidden=!SILO;});
 document.querySelectorAll(".core-only").forEach(function(n){n.hidden=SILO;});
 $("account-menu-wrap").hidden=false;
 $("account-menu-trigger").classList.toggle("account-trigger-static",SILO);
 $("account-menu-trigger").setAttribute("aria-haspopup",String(!SILO));
 $("identity-name").textContent=session.user||"User";
 $("identity-role").textContent=tr(session.rank>=100?"Owner":session.rank>=50?"Administrator":"User");
 $("logout").hidden=SILO;closeAccountMenu();
 $("add-open").hidden=SILO;
 $("settings-open").hidden=false;
 document.querySelectorAll(".admin-poster").forEach(function(n){n.hidden=!session.can_admin;});
 $("automatic-cover-note").hidden=!!session.can_admin;
 $("users-tab").hidden=SILO||session.rank<50;
 $("server-tab").hidden=SILO||session.rank<100;
 $("logs-tab").hidden=SILO||session.rank<100;
 $("subscribe-form").hidden=!session.can_admin;
 // A verified session switches the shell immediately; secondary data loads
 // must not leave the login form visible over the authenticated interface.
 showView(SILO?"search":"library");
 $("login-view").hidden=true;
 await loadPreferences();
 await loadLocale();
 if(!SILO){
  try{
   var savedRefresh=localStorage.getItem("p2play.libraryRefresh."+userKey);
   if(["5","10","30","60","0"].indexOf(savedRefresh)>=0)$("library-refresh-interval").value=savedRefresh;
   var savedLogRefresh=localStorage.getItem("p2play.logRefresh."+userKey);
   if(["0","1","2","5","10","30","60"].indexOf(savedLogRefresh)>=0)$("logs-refresh-interval").value=savedLogRefresh;
  }catch(_){}
  configureLibraryRefresh();
  try{await loadLibrary();}catch(e){initialLoadError=e.message||"Could not load the library.";}
  try{await loadContinue();}catch(e){initialLoadError=e.message||"Could not load playback progress.";}
 }
 $("login-view").hidden=true;
 if(initialLoadError)status(initialLoadError,true);
 else status(SILO?"Search catalogs.":"Library is ready.");
}
$("add-open").addEventListener("click",openAddModal);
$("add-close").addEventListener("click",function(){closeModal("add-modal");});
$("add-cancel").addEventListener("click",function(){closeModal("add-modal");});
$("add-search-open").addEventListener("click",function(){$("add-form-panel").hidden=true;$("add-search-panel").hidden=false;$("add-query").focus();});
$("add-search-close").addEventListener("click",function(){$("add-search-panel").hidden=true;$("add-form-panel").hidden=false;});
$("add-search-cancel").addEventListener("click",function(){$("add-search-panel").hidden=true;$("add-form-panel").hidden=false;});
$("add-search-form").addEventListener("submit",function(e){e.preventDefault();run(async function(){var data=await searchCatalog($("add-query").value,$("add-tag").value);renderResults(data.results||[],"add-search-results",selectCatalogResult,data.names);});});
$("settings-open").addEventListener("click",function(){showView("preferences");});
$("settings-close").addEventListener("click",function(){showView(activeMainView);});
document.querySelectorAll("[data-settings-view]").forEach(function(tab){tab.addEventListener("click",function(){run(async function(){var view=tab.dataset.settingsView;showView(view);if(view==="lists")await loadLists();else if(view==="server")await loadServer();else if(view==="logs")await loadLogs();else if(view==="users")await loadUsers();else if(view==="settings")await loadConnection();});});});
$("theme-toggle").addEventListener("click",function(){run(toggleTheme);});
$("setting-disk-cache-enabled").addEventListener("change",function(){$("disk-cache-size-control").hidden=!this.checked;});
$("account-menu-trigger").addEventListener("click",function(){if(!SILO)openAccountMenu();});
$("account-menu-wrap").addEventListener("mouseenter",function(){if(!SILO)openAccountMenu();});
$("account-menu-wrap").addEventListener("mouseleave",function(){if(!SILO)closeAccountMenu();});
document.addEventListener("pointerdown",function(e){if(!$("account-menu-wrap").contains(e.target))closeAccountMenu();});
$("language-select").addEventListener("change",function(){run(function(){return setLanguage($("language-select").value);});});
document.querySelectorAll(".modal-backdrop").forEach(function(modal){modal.addEventListener("click",function(e){if(e.target!==modal)return;if(modal.id==="settings-modal")showView(activeMainView);else if(modal.id==="dialog-modal")closeDialog(null);else if(modal.id==="list-policy-modal")closeListPolicy();else closeModal(modal.id);});});
$("dialog-form").addEventListener("submit",function(e){e.preventDefault();var promptMode=!$("dialog-input-wrap").hidden,value=$("dialog-input").value;if(promptMode&&$("dialog-input").required&&!value.trim()){$("dialog-message").textContent=tr("A value is required.");return;}closeDialog(promptMode?value:true);});
$("dialog-cancel").addEventListener("click",function(){closeDialog(null);});
$("dialog-close").addEventListener("click",function(){closeDialog(null);});
document.addEventListener("keydown",function(e){if(e.key!=="Escape")return;if(!$("dialog-modal").hidden)closeDialog(null);else if(!$("list-policy-modal").hidden)closeListPolicy();else if(!$("add-modal").hidden)closeModal("add-modal");else if(!$("settings-modal").hidden)showView(activeMainView);else closeAccountMenu();});
$("setting-disk-cache-size").addEventListener("input",function(){$("setting-disk-cache-size-value").textContent=this.value+" GiB";});
$("setting-readahead").addEventListener("input",function(){$("setting-readahead-value").textContent=this.value+"%";});
$("setting-preload").addEventListener("input",function(){$("setting-preload-value").textContent=this.value+"%";});
document.title="MediaMesh · "+HOST;run(start);
}());