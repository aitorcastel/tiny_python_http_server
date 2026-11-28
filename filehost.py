#!/usr/bin/env python3
"""
filehost.py - a tiny self-contained file hosting server (Python 3.8+, stdlib only).

Features
  * Web UI: drag-and-drop / multi-file upload with progress, file list, delete
  * Streams uploads straight to disk (no size held in memory)
  * Downloads with proper Content-Type, caching (304) and resumable Range requests
  * Optional token auth for uploads/deletes (downloads stay public)
  * Optional private mode: downloads and listing require the auth header too
  * Upload size limit, safe filenames, no overwrites ("name (1).ext")

Usage
  python filehost.py                         # serve ./uploads on :8000
  python filehost.py -p 8080 -d /srv/files --token s3cret --max-size 500
  python filehost.py --token s3cret --private   # downloads need the header too

CLI usage
  curl -O http://localhost:8000/photo.jpg -H "Authorization: Bearer s3cret"   # --private
  curl -T photo.jpg http://localhost:8000/photo.jpg -H "Authorization: Bearer s3cret"
  curl -X DELETE http://localhost:8000/photo.jpg -H "Authorization: Bearer s3cret"
"""

import argparse
import html
import json
import mimetypes
import os
import re
import shutil
import tempfile
import time
import unicodedata
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit, parse_qs

CHUNK = 1024 * 1024  # 1 MiB


def safe_name(raw: str) -> str:
    """Turn an arbitrary client-supplied name into a safe flat filename."""
    name = unicodedata.normalize("NFC", os.path.basename(raw.replace("\\", "/")))
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", name).strip(" .")
    return name[:200] or "file"


def unique_path(directory: str, name: str) -> str:
    stem, ext = os.path.splitext(name)
    candidate, n = name, 1
    while os.path.exists(os.path.join(directory, candidate)):
        candidate = f"{stem} ({n}){ext}"
        n += 1
    return os.path.join(directory, candidate)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


class FileHostHandler(SimpleHTTPRequestHandler):
    server_version = "FileHost/1.0"
    # set from main()
    root = "uploads"
    token = None
    private = False
    max_bytes = 0

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=self.root, **kwargs)

    # ---------- helpers ----------
    def _path_name(self):
        """Return the flat filename addressed by the URL, or None for '/'."""
        path = unquote(urlsplit(self.path).path).lstrip("/")
        return safe_name(path) if path else None

    def _authorized(self, header_only=False) -> bool:
        if not self.token:
            return True
        auth = self.headers.get("Authorization", "")
        if auth == f"Bearer {self.token}":
            return True
        if header_only:
            return False
        qs = parse_qs(urlsplit(self.path).query)
        return qs.get("token", [None])[0] == self.token

    def _read_allowed(self) -> bool:
        """In private mode, reads need the Authorization header (no ?token=)."""
        return not self.private or self._authorized(header_only=True)

    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _files(self):
        out = []
        with os.scandir(self.root) as it:
            for e in it:
                if e.is_file() and not e.name.startswith("."):
                    st = e.stat()
                    out.append({"name": e.name, "size": st.st_size, "mtime": st.st_mtime})
        return sorted(out, key=lambda f: f["mtime"], reverse=True)

    # ---------- GET / HEAD ----------
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            return self._index()
        if not self._read_allowed():
            return self._json(401, {"error": "unauthorized"})
        if path == "/api/files":
            return self._json(200, self._files())
        name = self._path_name()
        if name is None or not os.path.isfile(os.path.join(self.root, name)):
            return self.send_error(HTTPStatus.NOT_FOUND, "File not found")
        rng = self.headers.get("Range")
        if rng:
            return self._send_range(os.path.join(self.root, name), rng)
        return super().do_GET()  # handles Content-Type, Last-Modified, 304

    def do_HEAD(self):
        path = urlsplit(self.path).path
        if path != "/" and not self._read_allowed():
            self.send_response(401)
            self.end_headers()
            return
        if path in ("/", "/api/files"):
            self.send_response(200)
            self.end_headers()
            return
        super().do_HEAD()

    def translate_path(self, path):
        # Flat namespace: never allow sub-paths or traversal.
        name = safe_name(unquote(urlsplit(path).path).lstrip("/"))
        return os.path.join(self.root, name)

    def end_headers(self):
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def guess_type(self, path):
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        # Don't let uploaded HTML/SVG/JS run on this origin; download it instead.
        if ctype in ("text/html", "image/svg+xml", "application/javascript",
                     "text/javascript", "application/xhtml+xml"):
            return "text/plain; charset=utf-8"
        return ctype

    def _send_range(self, fpath, rng):
        size = os.path.getsize(fpath)
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
        if not m or (not m.group(1) and not m.group(2)):
            return super().do_GET()
        start, end = m.group(1), m.group(2)
        if start == "":  # suffix range: last N bytes
            start, end = max(0, size - int(end)), size - 1
        else:
            start, end = int(start), min(int(end) if end else size - 1, size - 1)
        if start >= size or start > end:
            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return
        length = end - start + 1
        self.send_response(HTTPStatus.PARTIAL_CONTENT)
        self.send_header("Content-Type", self.guess_type(fpath))
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(length))
        self.end_headers()
        with open(fpath, "rb") as f:
            f.seek(start)
            while length > 0:
                chunk = f.read(min(CHUNK, length))
                if not chunk:
                    break
                self.wfile.write(chunk)
                length -= len(chunk)

    # ---------- PUT (upload) ----------
    def do_PUT(self):
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})
        name = self._path_name()
        if not name:
            return self._json(400, {"error": "missing filename in URL"})
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._json(411, {"error": "Content-Length required"})
        if self.max_bytes and length > self.max_bytes:
            return self._json(413, {"error": f"file exceeds {human(self.max_bytes)} limit"})

        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".upload-")
        try:
            remaining = length
            with os.fdopen(fd, "wb") as out:
                while remaining > 0:
                    chunk = self.rfile.read(min(CHUNK, remaining))
                    if not chunk:
                        raise ConnectionError("client disconnected")
                    out.write(chunk)
                    remaining -= len(chunk)
            dest = unique_path(self.root, name)
            os.replace(tmp, dest)
        except Exception as exc:
            if os.path.exists(tmp):
                os.remove(tmp)
            return self._json(500, {"error": str(exc)})

        final = os.path.basename(dest)
        self.log_message("uploaded %s (%s)", final, human(length))
        return self._json(201, {"name": final, "size": length, "url": "/" + quote(final)})

    do_POST = do_PUT  # allow POST /name with raw body too

    # ---------- DELETE ----------
    def do_DELETE(self):
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})
        name = self._path_name()
        fpath = os.path.join(self.root, name or "")
        if not name or not os.path.isfile(fpath):
            return self._json(404, {"error": "not found"})
        os.remove(fpath)
        self.log_message("deleted %s", name)
        return self._json(200, {"deleted": name})

    # ---------- UI ----------
    def _index(self):
        total = "-" if self.private else human(sum(f["size"] for f in self._files()))
        page = INDEX_HTML.replace("{{AUTH}}", "true" if self.token else "false") \
                         .replace("{{PRIVATE}}", "true" if self.private else "false") \
                         .replace("{{LIMIT}}", str(self.max_bytes)) \
                         .replace("{{TOTAL}}", html.escape(total))
        body = page.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


INDEX_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>File Host</title>
<style>
  :root{--bg:#f6f7f9;--card:#fff;--fg:#1d2330;--mute:#6b7280;--acc:#2563eb;--bd:#e5e7eb;--err:#dc2626}
  @media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--fg:#e7e9ee;--mute:#9aa1ad;--bd:#2a2f3a}}
  *{box-sizing:border-box} body{margin:0;font:15px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
  main{max-width:820px;margin:40px auto;padding:0 16px}
  h1{font-size:22px;margin:0 0 4px} .sub{color:var(--mute);margin:0 0 20px}
  .card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:16px;margin-bottom:16px}
  #drop{border:2px dashed var(--bd);border-radius:10px;padding:32px;text-align:center;cursor:pointer;transition:.15s}
  #drop.over{border-color:var(--acc);background:color-mix(in srgb,var(--acc) 8%,transparent)}
  input[type=password]{width:100%;padding:8px 10px;border:1px solid var(--bd);border-radius:8px;background:transparent;color:inherit}
  .row{display:flex;align-items:center;gap:12px;padding:10px 4px;border-bottom:1px solid var(--bd)}
  .row:last-child{border-bottom:0} .name{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .name a{color:inherit;text-decoration:none} .name a:hover{color:var(--acc)}
  .meta{color:var(--mute);font-size:13px;white-space:nowrap}
  button{border:1px solid var(--bd);background:transparent;color:inherit;border-radius:6px;padding:4px 10px;cursor:pointer;font-size:13px}
  button:hover{border-color:var(--acc);color:var(--acc)} button.del:hover{border-color:var(--err);color:var(--err)}
  progress{width:120px} .err{color:var(--err)} .empty{color:var(--mute);text-align:center;padding:20px}
</style></head><body><main>
<h1>File Host</h1><p class="sub">Total stored: <span id="total">{{TOTAL}}</span></p>

<div class="card" id="authbox" hidden>
  <label for="token" id="tokenlabel">Access token (needed to upload or delete)</label>
  <input type="password" id="token" placeholder="token">
</div>

<div class="card">
  <div id="drop">Drop files here or <b>click to choose</b><br><small class="meta" id="limit"></small></div>
  <input type="file" id="picker" multiple hidden>
  <div id="queue"></div>
</div>

<div class="card"><div id="list"></div></div>

<script>
const AUTH={{AUTH}}, PRIVATE={{PRIVATE}}, LIMIT={{LIMIT}};
const $=s=>document.querySelector(s);
const fmt=n=>{const u=["B","KB","MB","GB","TB"];let i=0;while(n>=1024&&i<4){n/=1024;i++}return (i?n.toFixed(1):n)+" "+u[i]};
const tokenEl=$("#token");
if(AUTH){$("#authbox").hidden=false;try{tokenEl.value=localStorage.getItem("fh_token")||""}catch(e){}
  tokenEl.oninput=()=>{try{localStorage.setItem("fh_token",tokenEl.value)}catch(e){}if(PRIVATE)refresh()}}
if(PRIVATE)$("#tokenlabel").textContent="Access token (needed to view, download, upload or delete)";
if(LIMIT)$("#limit").textContent="Max "+fmt(LIMIT)+" per file";
const hdrs=()=>AUTH?{"Authorization":"Bearer "+tokenEl.value}:{};

// Fetch with the auth header and save the result, so downloads work in private mode.
async function download(f,e){
  const btn=e.currentTarget, label=btn.textContent; btn.disabled=true; btn.textContent="...";
  try{
    const res=await fetch("/"+encodeURIComponent(f.name),{headers:hdrs(),cache:"no-store"});
    if(!res.ok){let m=res.status+" "+res.statusText;try{m=(await res.json()).error}catch(_){}throw new Error(m)}
    const a=document.createElement("a"); a.href=URL.createObjectURL(await res.blob()); a.download=f.name;
    document.body.appendChild(a); a.click(); a.remove(); setTimeout(()=>URL.revokeObjectURL(a.href),10000);
  }catch(err){alert("Download failed: "+err.message)}
  finally{btn.disabled=false; btn.textContent=label}
}

async function refresh(){
  const list=$("#list");
  const res=await fetch("/api/files",{cache:"no-store",headers:PRIVATE?hdrs():{}});
  if(!res.ok){list.innerHTML='<div class="empty">Enter the access token to see files</div>';$("#total").textContent="-";return}
  const files=await res.json();
  $("#total").textContent=fmt(files.reduce((a,f)=>a+f.size,0));
  list.innerHTML="";
  if(!files.length){list.innerHTML='<div class="empty">No files yet</div>';return}
  for(const f of files){
    const url="/"+encodeURIComponent(f.name), r=document.createElement("div"); r.className="row";
    r.innerHTML=`<div class="name"><a href="${url}" target="_blank" rel="noopener"></a></div>
      <span class="meta">${fmt(f.size)} · ${new Date(f.mtime*1000).toLocaleString()}</span>
      <button class="copy">Copy link</button><button class="dl">Download</button>
      <button class="del">Delete</button>`;
    const link=r.querySelector(".name a"); link.textContent=f.name;
    if(PRIVATE)link.onclick=e=>{e.preventDefault();r.querySelector(".dl").click()};
    r.querySelector(".dl").onclick=e=>download(f,e);
    r.querySelector(".copy").onclick=e=>{navigator.clipboard.writeText(location.origin+url);e.target.textContent="Copied!";setTimeout(()=>e.target.textContent="Copy link",1200)};
    r.querySelector(".del").onclick=async()=>{ if(!confirm("Delete "+f.name+"?"))return;
      const res=await fetch(url,{method:"DELETE",headers:hdrs()}); if(!res.ok)alert((await res.json()).error); refresh()};
    list.appendChild(r);
  }
}

function upload(file){
  const r=document.createElement("div"); r.className="row";
  r.innerHTML='<div class="name"></div><progress max="100" value="0"></progress><span class="meta"></span>';
  r.querySelector(".name").textContent=file.name; $("#queue").appendChild(r);
  const bar=r.querySelector("progress"), meta=r.querySelector(".meta");
  if(LIMIT&&file.size>LIMIT){meta.innerHTML='<span class="err">too large</span>';bar.remove();return}
  const xhr=new XMLHttpRequest(); xhr.open("PUT","/"+encodeURIComponent(file.name));
  for(const[k,v]of Object.entries(hdrs()))xhr.setRequestHeader(k,v);
  xhr.upload.onprogress=e=>{if(e.lengthComputable){bar.value=e.loaded/e.total*100;meta.textContent=fmt(e.loaded)+" / "+fmt(e.total)}};
  xhr.onload=()=>{ if(xhr.status<300){r.remove();refresh()}
    else{bar.remove();let m="error";try{m=JSON.parse(xhr.responseText).error}catch(e){}meta.innerHTML='<span class="err"></span>';meta.firstChild.textContent=m}};
  xhr.onerror=()=>{bar.remove();meta.innerHTML='<span class="err">network error</span>'};
  xhr.send(file);
}

const drop=$("#drop"), picker=$("#picker");
drop.onclick=()=>picker.click();
picker.onchange=()=>{[...picker.files].forEach(upload);picker.value=""};
["dragenter","dragover"].forEach(ev=>drop.addEventListener(ev,e=>{e.preventDefault();drop.classList.add("over")}));
["dragleave","drop"].forEach(ev=>drop.addEventListener(ev,e=>{e.preventDefault();drop.classList.remove("over")}));
drop.addEventListener("drop",e=>[...e.dataTransfer.files].forEach(upload));
refresh();
</script></main></body></html>
"""


def main():
    ap = argparse.ArgumentParser(description="Tiny file hosting server")
    ap.add_argument("-p", "--port", type=int, default=8000)
    ap.add_argument("-b", "--bind", default="0.0.0.0", help="address to bind (default all)")
    ap.add_argument("-d", "--dir", default="uploads", help="storage directory")
    ap.add_argument("--token", default=os.environ.get("FILEHOST_TOKEN"),
                    help="require this token to upload/delete (or set FILEHOST_TOKEN)")
    ap.add_argument("--private", action="store_true",
                    default=os.environ.get("FILEHOST_PRIVATE", "") not in ("", "0"),
                    help="also require the Authorization header to list/download (needs --token)")
    ap.add_argument("--max-size", type=float, default=0, help="max upload size in MB (0 = unlimited)")
    args = ap.parse_args()
    if args.private and not args.token:
        ap.error("--private requires --token (or FILEHOST_TOKEN)")

    os.makedirs(args.dir, exist_ok=True)
    # clean up partial uploads from a previous crash
    for f in os.listdir(args.dir):
        if f.startswith(".upload-"):
            os.remove(os.path.join(args.dir, f))

    FileHostHandler.root = os.path.abspath(args.dir)
    FileHostHandler.token = args.token
    FileHostHandler.private = args.private
    FileHostHandler.max_bytes = int(args.max_size * 1024 * 1024)

    srv = ThreadingHTTPServer((args.bind, args.port), FileHostHandler)
    print(f"Serving {FileHostHandler.root} on http://{args.bind}:{args.port}"
          f"  (auth: {'on' if args.token else 'OFF'}, private: {'on' if args.private else 'off'}, limit: "
          f"{human(FileHostHandler.max_bytes) if FileHostHandler.max_bytes else 'none'})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
