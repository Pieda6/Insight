# Registry object store

The release registry lives in an S3-style object store. `python3 -m store --port PORT` (run
from /app/store) starts a local copy for development. Production speaks the same HTTP API.

| Request | Meaning |
|---|---|
| `PUT /o/<key>` | Store the request body under `<key>`. With `If-None-Match: *` only if the key does not exist; with `If-Match: <etag>` only if the current object has that ETag. 200 `{"key", "etag"}`, 412 when the condition fails. Without a condition the object is replaced. |
| `GET /o/<key>` | 200 with the object's bytes and its `ETag` header, 404 when missing. |
| `HEAD /o/<key>` | As GET, without the body. |
| `DELETE /o/<key>` | Optional `If-Match`. 204, 404, or 412. |
| `GET /list?prefix=P&after=K&limit=N` | `{"keys": [...], "next": K or null}`: keys starting with P, in byte order, after K (exclusive). Continue with `after=<next>` until `next` is null. |

Keys are URL-encoded in the path. The ETag of an object is the sha256 hex digest of its bytes
(sent quoted in the header, unquoted in JSON bodies).

The production store is shared by every pipeline machine and is not always well behaved. It
answers 503 when overloaded, it drops connections both before and after carrying out a request
(so a write can take effect although no answer arrives), it can be slow, and a list page can
hold fewer keys than `limit` even when more follow. The local copy can imitate this:
`--fault-rate R --seed S --delay-ms D --short-pages`.
