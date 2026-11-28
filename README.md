# tiny_python_http_server

A small, self-contained file hosting server in a single Python file. It uses only the standard library, so there is nothing to install.

## Features

- **Web UI**: drag-and-drop or multi-file upload with progress bars, a file list, copy-link, download and delete buttons. It follows the system light/dark theme.
- **Streaming uploads**: files are written to disk in 1 MiB chunks, so large uploads don't fill memory. Partial uploads go to a temp file and are moved into place only when complete.
- **Downloads**: correct `Content-Type`, `Last-Modified` / `304 Not Modified` caching, and resumable `Range` requests.
- **Optional token auth**: uploads and deletes can require a token. Downloads and the file list stay public unless private mode is on.
- **Private mode** (optional): downloads and the file list also require the `Authorization` header.
- **Upload size limit** (optional).
- **Safe filenames**: names are flattened (no subdirectories or path traversal) and stripped of unsafe characters. Existing files are never overwritten; duplicates become `name (1).ext`, `name (2).ext`, and so on.
- **XSS-safe serving**: uploaded HTML, SVG, XHTML and JavaScript are served as `text/plain`, so they can't run on the server's origin.

## Requirements

Python 3.8 or newer.

## Quick start

```sh
python filehost.py
```

Then open http://localhost:8000. Files are stored in `./uploads`, which is created if it doesn't exist.

## Options

| Flag | Default | Description |
| --- | --- | --- |
| `-p`, `--port` | `8000` | Port to listen on |
| `-b`, `--bind` | `0.0.0.0` | Address to bind (all interfaces by default) |
| `-d`, `--dir` | `uploads` | Storage directory |
| `--token` | `$FILEHOST_TOKEN` | Require this token to upload or delete |
| `--private` | off (`$FILEHOST_PRIVATE`) | Also require the `Authorization` header to list or download files. Needs `--token`. |
| `--max-size` | `0` | Max upload size in MB (`0` = unlimited) |

Example:

```sh
python filehost.py -p 8080 -d /srv/files --token s3cret --max-size 500
```

The token can also be set through the environment instead of the command line:

```sh
FILEHOST_TOKEN=s3cret python filehost.py
```

### Private mode

```sh
python filehost.py --token s3cret --private
```

With `--private`, `GET` and `HEAD` on files and `/api/files` return `401` unless the request carries `Authorization: Bearer <token>`. The `?token=` query parameter is **not** accepted for these requests, so the token can't leak through shared links, browser history or server logs. The web UI page itself still loads; enter the token there to see and download files.

## HTTP API

All files live in one flat namespace at `/<filename>`.

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/` | Web UI |
| `GET` | `/api/files` | JSON list of files (`name`, `size`, `mtime`), newest first |
| `GET` | `/<name>` | Download a file (supports `Range`) |
| `PUT` / `POST` | `/<name>` | Upload the raw request body as `<name>`. Requires `Content-Length`. |
| `DELETE` | `/<name>` | Delete a file |

When a token is set, `PUT`, `POST` and `DELETE` need either an `Authorization: Bearer <token>` header or a `?token=<token>` query parameter.

### Examples with curl

```sh
# Upload
curl -T photo.jpg http://localhost:8000/photo.jpg -H "Authorization: Bearer s3cret"

# Download (resumable with -C -)
curl -O -C - http://localhost:8000/photo.jpg

# Download in private mode
curl -O http://localhost:8000/photo.jpg -H "Authorization: Bearer s3cret"

# List files
curl http://localhost:8000/api/files

# Delete
curl -X DELETE http://localhost:8000/photo.jpg -H "Authorization: Bearer s3cret"
```

A successful upload returns `201` with the stored name, which may differ from the one you sent if it was sanitized or already taken:

```json
{"name": "photo (1).jpg", "size": 48213, "url": "/photo%20(1).jpg"}
```

Errors are returned as JSON, `{"error": "..."}`, with status `400`, `401`, `404`, `411`, `413` or `500`.

## Security notes

- Without `--token`, **anyone who can reach the server can upload and delete files**. By default it binds to all interfaces; use `-b 127.0.0.1` to keep it local.
- With a token but without `--private`, downloads and the file list are public.
- In private mode the web UI downloads a file into browser memory before saving it, so very large files are better fetched with curl.
- The server speaks plain HTTP. Put it behind a TLS-terminating reverse proxy (nginx, Caddy, etc.) if it's exposed to the internet, since the token would otherwise be sent in clear text.
- The web UI keeps the token in the browser's `localStorage`.
