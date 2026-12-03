# Native library and list-dialog API contract

Status: draft specification for the companion pPlay dialog work.

## Responsibility boundary

The Filer layout and all modal dialogs belong to pPlay. P2Play remains the authenticated source of the current user's torrent library, the public catalog, list inventory and list policy. Do not reproduce client UI state in the daemon and do not redesign the existing MediaMesh Web-UI as part of this companion task.

An initial source audit found that the main API surface already exists. This PR should first lock that behaviour with regression coverage and change server code only if a concrete contract gap is found.

## Existing API surface used by the client

- `GET /api/v1/library/torrents`: current-user library, with `q`, `category` (including `none`), `sort=date|title|size`, `order=asc|desc`, `offset` and `limit`. The response contains `items`, `total`, `total_all`, `offset`, `limit` and `categories`. Filtering and sorting happen before paging; the maximum page size is 1000.
- `GET /api/v1/library/categories`: categories present in the current user's library.
- Catalog search: query and tag search can be scoped to one or more list public keys. An empty list filter searches the full catalog.
- `GET /api/v1/lists` and `GET /api/v1/lists/discover`: subscribed lists and lists known by directory discovery.
- `GET /api/v1/lists/{pubkey}/status`: public list metadata and network state.
- `GET /api/v1/lists/{pubkey}/policy` and `POST /api/v1/lists/{pubkey}/policy`: selected shards, available files and the record/media/cache budgets.
- `POST /api/v1/lists/{pubkey}` and `DELETE /api/v1/lists/{pubkey}`: subscribe and unsubscribe. Mutations remain owner/admin restricted.

The existing API contract, rather than a Filer-specific virtual path, is the boundary between the two repositories.

## Work and regression checklist

- [ ] Prove that a complete library can be reconstructed from `total`, `offset` and `limit`, including a library larger than one 1000-item page. No torrent may silently disappear because the client fetched only the first page.
- [ ] Cover empty libraries, a single item, duplicate titles, large result sets and stable ordering for date/title/size in both directions.
- [ ] Cover text search, every-category, a concrete category and uncategorized (`category=none`); verify that category enumeration corresponds to the unfiltered library.
- [ ] Cover catalog search with no list selected, one selected list and multiple selected lists. Invalid public keys must not widen a selected-list search to the whole catalog.
- [ ] Cover subscribed-list inventory, discovery, status, subscription, unsubscription and policy read/update, including permission failures for a non-admin user.
- [ ] Verify owner/account isolation: a client sees only the authenticated user's library while public catalog/list data remains governed by its existing visibility rules.
- [ ] Keep list-policy budgets and shard selection persistent and compatible with the current Web-UI; do not silently reset them when a client merely opens Manage lists.
- [ ] Keep the in-tree MediaMesh Web-UI working; when a deliberate API change affects it, update its caller in the same development line. Do not retain obsolete routes or response fields solely for interim native pPlay builds or forks.

## Pre-release contract policy

The native API surface used by the pPlay integration has not shipped in a pPlay release. It is a pre-release implementation contract, not a compatibility promise to interim builds or external forks. API routes, parameters and response shapes may be simplified or reshaped when that reduces complexity; there is no need to preserve legacy variants solely for unreleased clients. Keep the in-tree MediaMesh Web-UI working by updating its caller in the same change if an API adjustment affects it. Filer service paths and `watch_later` state are client-side details and do not require server-side compatibility or migration.

## Non-goals

- No dialog or Filer implementation in P2Play.
- No local media probing in pPlay. Media metadata and artwork for P2Play files remain server-owned.
- No change to TorrServer playback/probing in pPlay.
- No change to the low-memory cache defaults, RAM/disk cache policy, or NAND-sensitive storage behaviour.
- No destructive change to the current Web-UI; it remains a reference for the minimal Manage lists dialog.

## Acceptance

The companion work is complete when the API regression suite proves the behaviours above and the pPlay client can use the native endpoints for library pagination, search, categories, list selection and list management without adding filesystem-like service directories or server-side UI state. The in-tree MediaMesh Web-UI remains functional; no compatibility guarantee is made for unreleased native pPlay builds or forks.
