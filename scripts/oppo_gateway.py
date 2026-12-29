#!/usr/bin/env python3
"""Unified authenticated HTTP gateway on 127.0.0.1:8090.

Architecture:
- /oppo, /oppo/* -> Authenticated OPPO Health ZIP/CSV upload web UI & REST API
  * Enforces HTTP Basic Auth verified against /srv/health/config/webdav.htpasswd (bcrypt)
  * Zero anonymous upload or download
  * Streams uploads to disk with strict size & extension enforcement
  * Triggers oppo_importer.import_specific_file() and returns structured import status
- All other paths (/, /batches/*, /receipts/*, all HTTP/WebDAV methods) ->
  Transparent streaming reverse proxy to local health-webdav.service (127.0.0.1:8092)
  preserving exact method, path, headers (Host, Authorization, Destination, Overwrite, Depth),
  body streaming, and status codes without interfering with HealthBridge sync.
"""

from __future__ import annotations

import base64
import hmac
import http.client
import http.server
import html
import json
import os
import re
import socketserver
import sqlite3
import tempfile
import threading
import time
import urllib.parse
from email.parser import BytesParser
from email.policy import default as email_default_policy
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import bcrypt

from config import get_base_dir, get_logger, load_config, read_json
from cloud_sync import upload_cloud_dir
from oppo_importer import get_sync_watermarks, import_specific_file, receive_incremental_chunk
from oppo_schema import ensure_oppo_fusion_schema

GATEWAY_HOST = os.environ.get("HEALTH_GATEWAY_HOST", "127.0.0.1")
GATEWAY_PORT = int(os.environ.get("HEALTH_GATEWAY_PORT", "8090"))
WEBDAV_UPSTREAM_HOST = os.environ.get("HEALTH_WEBDAV_HOST", "127.0.0.1")
WEBDAV_UPSTREAM_PORT = int(os.environ.get("HEALTH_WEBDAV_PORT", "8092"))

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


class HtpasswdAuth:
    """Verify HTTP Basic Auth (bcrypt htpasswd) OR Bearer Token (/srv/health/config/oppo_sync.token)."""

    def __init__(self, htpasswd_path: Path, bearer_token_path: Optional[Path] = None):
        self.path = htpasswd_path
        self.bearer_path = bearer_token_path
        self._mtime = 0.0
        self._users: Dict[str, bytes] = {}
        self._tok_mtime = 0.0
        self._bearer_token = ""
        self._lock = threading.Lock()

    def _reload(self) -> None:
        if self.path.exists():
            st = self.path.stat()
            if st.st_mtime != self._mtime or not self._users:
                users: Dict[str, bytes] = {}
                for line in self.path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or ":" not in line:
                        continue
                    u, h = line.split(":", 1)
                    h_clean = h.strip()
                    if h_clean.startswith("$2y$"):
                        h_clean = "$2b$" + h_clean[4:]
                    users[u.strip()] = h_clean.encode("utf-8")
                self._users = users
                self._mtime = st.st_mtime
        if self.bearer_path and self.bearer_path.exists():
            st2 = self.bearer_path.stat()
            if st2.st_mtime != self._tok_mtime:
                self._bearer_token = self.bearer_path.read_text(encoding="utf-8").strip()
                self._tok_mtime = st2.st_mtime

    def check(self, auth_header: Optional[str]) -> Optional[str]:
        if not auth_header:
            return None
        if auth_header.startswith("Bearer "):
            candidate = auth_header[7:].strip()
            if not candidate:
                return None
            with self._lock:
                self._reload()
                expected = self._bearer_token
            if expected and hmac.compare_digest(candidate, expected):
                return "oppo-token"
            return None
        if not auth_header.startswith("Basic "):
            return None
        try:
            decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            user, pwd = decoded.split(":", 1)
        except Exception:
            return None
        with self._lock:
            self._reload()
            hashed = self._users.get(user)
        if not hashed:
            return None
        try:
            if bcrypt.checkpw(pwd.encode("utf-8"), hashed):
                return user
        except Exception:
            return None
        return None


UPLOAD_PAGE_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>HealthBridge · OPPO 健康数据导入</title>
<style>
  :root { color-scheme: dark; --bg:#0d1117; --card:#161b22; --bd:#30363d; --fg:#e6edf3; --muted:#8b949e; --acc:#58a6ff; --ok:#3fb950; --warn:#d29922; --err:#f85149; }
  * { box-sizing: border-box; }
  body { margin:0; padding:16px; background:var(--bg); color:var(--fg); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"PingFang SC","Microsoft YaHei",sans-serif; line-height:1.5; }
  .wrap { max-width:860px; margin:0 auto; }
  h1 { font-size:1.35rem; margin:0 0 6px; }
  .sub { color:var(--muted); font-size:0.9rem; margin-bottom:16px; }
  .card { background:var(--card); border:1px solid var(--bd); border-radius:12px; padding:16px; margin-bottom:16px; }
  .btn { display:inline-block; background:var(--acc); color:#0d1117; font-weight:600; border:none; border-radius:8px; padding:10px 18px; font-size:0.95rem; cursor:pointer; }
  .btn:disabled { opacity:0.5; cursor:not-allowed; }
  input[type=file] { width:100%; padding:12px; border:1px dashed var(--bd); border-radius:8px; background:#0d1117; color:var(--fg); margin-bottom:12px; }
  .bar-bg { width:100%; height:10px; background:#21262d; border-radius:6px; overflow:hidden; margin:10px 0; display:none; }
  .bar-fg { height:100%; width:0%; background:var(--acc); transition:width 0.2s; }
  .badge { display:inline-block; padding:2px 8px; border-radius:12px; font-size:0.8rem; font-weight:600; }
  .ok { background:rgba(63,185,80,.15); color:var(--ok); }
  .dup { background:rgba(210,153,34,.15); color:var(--warn); }
  .err { background:rgba(248,81,73,.15); color:var(--err); }
  table { width:100%; border-collapse:collapse; font-size:0.86rem; margin-top:8px; }
  th, td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--bd); word-break:break-all; }
  th { color:var(--muted); font-weight:600; }
  pre { background:#0d1117; border:1px solid var(--bd); border-radius:8px; padding:10px; overflow-x:auto; font-size:0.82rem; white-space:pre-wrap; }
  .meta-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:8px; margin-top:8px; }
  .kv { background:#0d1117; border:1px solid var(--bd); border-radius:8px; padding:8px 10px; }
  .kv .k { color:var(--muted); font-size:0.78rem; }
  .kv .v { font-size:0.95rem; font-weight:600; margin-top:2px; }
</style>
</head>
<body>
<div class="wrap">
  <h1>OPPO 健康原始导出数据导入</h1>
  <div class="sub">仅限已认证本人使用 · 支持上传手机端导出的 <code>.zip</code>（含 52 张 CSV + export_manifest.json）或单个 <code>.csv</code> · 自动校验 SHA-256、入库融合并同步至 Google Drive</div>

  <div class="card">
    <form id="upForm">
      <input type="file" id="fileInput" name="file" accept=".zip,.csv,application/zip,text/csv" required>
      <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
        <button type="submit" id="submitBtn" class="btn">上传并自动导入</button>
        <span id="statusText" style="color:var(--muted);font-size:0.9rem;"></span>
      </div>
      <div class="bar-bg" id="barBg"><div class="bar-fg" id="barFg"></div></div>
    </form>
    <div id="resultBox" style="margin-top:14px;"></div>
  </div>

  <div class="card">
    <div style="display:flex;justify-content:space-between;align-items:center;">
      <strong>最近导入记录</strong>
      <button type="button" onclick="loadHistory()" style="background:none;border:1px solid var(--bd);color:var(--fg);border-radius:6px;padding:4px 10px;cursor:pointer;font-size:0.82rem;">刷新</button>
    </div>
    <div id="histBox" style="margin-top:8px;color:var(--muted);">加载中…</div>
  </div>
</div>
<script>
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function badge(st){
  if(st==='success'||st==='ok') return '<span class="badge ok">成功</span>';
  if(st==='duplicate') return '<span class="badge dup">重复已跳过(幂等)</span>';
  if(st==='partial') return '<span class="badge dup">部分成功</span>';
  return '<span class="badge err">失败</span>';
}
function renderResult(d){
  const box=document.getElementById('resultBox');
  let htmlStr=`<div>${badge(d.status)} <strong>${esc(d.original_filename||'')}</strong> <span style="color:var(--muted);font-size:0.82rem;">(${esc(d.import_id||'')})</span></div>`;
  if(d.message) htmlStr+=`<div style="margin-top:6px;color:var(--warn);">${esc(d.message)}</div>`;
  if(d.error_message) htmlStr+=`<div style="margin-top:6px;color:var(--err);">错误原因：${esc(d.error_message)}</div>`;
  htmlStr+=`<div class="meta-grid">
    <div class="kv"><div class="k">数据覆盖范围</div><div class="v">${esc((d.date_min||'-')+' ~ '+(d.date_max||'-'))}</div></div>
    <div class="kv"><div class="k">成功表数 / 失败 / 跳过</div><div class="v">${esc(d.succeeded_tables??'-')} / ${esc(d.failed_tables??'-')} / ${esc(d.skipped_tables??'-')}</div></div>
    <div class="kv"><div class="k">总解析行数</div><div class="v">${esc(d.row_count??'-')}</div></div>
    <div class="kv"><div class="k">SHA-256</div><div class="v" style="font-size:0.78rem;">${esc((d.sha256||'').slice(0,16))}…</div></div>
  </div>`;
  if(d.fusion){
    const f=d.fusion;
    htmlStr+=`<div style="margin-top:8px;font-size:0.86rem;color:var(--muted);">双数据源融合：统一运动 <strong>${esc(f.canonical_total)}</strong> 次（精确匹配 ${esc(f.matched_exact)}，模糊匹配 ${esc(f.matched_fuzzy)}，仅 HC ${esc(f.hc_only)}，仅 OPPO ${esc(f.oppo_only)}，待核验 ${esc(f.needs_review)}）</div>`;
  }
  if(d.cloud_upload){
    htmlStr+=`<div style="margin-top:4px;font-size:0.86rem;color:var(--muted);">Google Drive 同步：<strong>${esc(d.cloud_upload.status||'')}</strong>（文件数 ${esc(d.cloud_upload.files??'-')}）</div>`;
  }
  box.innerHTML=htmlStr;
}
async function loadHistory(){
  try{
    const r=await fetch('/oppo/api/imports',{credentials:'same-origin'});
    const data=await r.json();
    const list=data.imports||[];
    if(!list.length){document.getElementById('histBox').innerHTML='暂无导入记录';return;}
    let t='<table><thead><tr><th>导入时间(UTC)</th><th>文件名</th><th>状态</th><th>覆盖日期</th><th>成功/失败表</th><th>行数</th></tr></thead><tbody>';
    for(const it of list){
      t+=`<tr><td>${esc(it.imported_at)}</td><td>${esc(it.original_filename)}</td><td>${badge(it.processing_status)}</td><td>${esc((it.date_min||'-')+' ~ '+(it.date_max||'-'))}</td><td>${esc(it.succeeded_tables)}/${esc(it.failed_tables)}</td><td>${esc(it.row_count)}</td></tr>`;
    }
    t+='</tbody></table>';
    document.getElementById('histBox').innerHTML=t;
  }catch(e){document.getElementById('histBox').innerHTML='读取历史失败：'+esc(e);}
}
document.getElementById('upForm').addEventListener('submit',function(ev){
  ev.preventDefault();
  const f=document.getElementById('fileInput').files[0];
  if(!f) return;
  const btn=document.getElementById('submitBtn');
  const st=document.getElementById('statusText');
  const bg=document.getElementById('barBg');
  const fg=document.getElementById('barFg');
  btn.disabled=true; bg.style.display='block'; fg.style.width='5%';
  st.textContent='正在上传 '+f.name+' ('+(f.size/1048576).toFixed(2)+' MB)…';
  const fd=new FormData(); fd.append('file',f);
  const xhr=new XMLHttpRequest();
  xhr.open('POST','/oppo/api/upload',true);
  xhr.withCredentials=true;
  xhr.upload.onprogress=function(e){
    if(e.lengthComputable){
      const pct=Math.min(95,Math.round(e.loaded*100/e.total));
      fg.style.width=pct+'%';
      if(pct>=95) st.textContent='上传完成，服务器正在校验、解析、融合并同步 Google Drive…';
    }
  };
  xhr.onload=function(){
    btn.disabled=false; fg.style.width='100%';
    try{
      const data=JSON.parse(xhr.responseText);
      st.textContent=xhr.status>=200&&xhr.status<300?'处理完成':'请求返回 HTTP '+xhr.status;
      renderResult(data);
      loadHistory();
    }catch(e){
      st.textContent='响应解析失败 (HTTP '+xhr.status+')';
      document.getElementById('resultBox').innerHTML='<pre>'+esc(xhr.responseText.slice(0,1000))+'</pre>';
    }
  };
  xhr.onerror=function(){btn.disabled=false; st.textContent='网络中断或上传失败';};
  xhr.send(fd);
});
loadHistory();
</script>
</body>
</html>
"""


def _sanitize_upload_filename(raw: str) -> str:
    name = os.path.basename((raw or "").replace("\\", "/")).strip()
    name = re.sub(r"[^A-Za-z0-9._\-\(\)\u4e00-\u9fff]+", "_", name)
    name = name.lstrip(".")
    if not name:
        name = f"oppo_upload_{int(time.time())}.zip"
    return name[:120]


class UnifiedGatewayHandler(http.server.BaseHTTPRequestHandler):
    server_version = "HealthBridgeGateway/2.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    auth: HtpasswdAuth
    base_dir: Path
    max_upload_bytes: int
    logger: Any

    def log_message(self, format: str, *args: Any) -> None:
        # Never log Authorization headers or personal data
        pass

    def _is_oppo_path(self) -> bool:
        p = urllib.parse.urlsplit(self.path).path
        return p == "/oppo" or p.startswith("/oppo/")

    def _send_json(self, code: int, obj: Any) -> None:
        body = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_unauthorized(self) -> None:
        body = b"401 Unauthorized\n"
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="OPPO Health Import"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _require_auth(self) -> Optional[str]:
        user = self.auth.check(self.headers.get("Authorization"))
        if not user:
            self._send_unauthorized()
            return None
        return user

    # ---------- Reverse Proxy to WebDAV (127.0.0.1:8092) ----------

    def _proxy_to_webdav(self) -> None:
        conn = http.client.HTTPConnection(WEBDAV_UPSTREAM_HOST, WEBDAV_UPSTREAM_PORT, timeout=300)
        try:
            fwd_headers: Dict[str, str] = {}
            for k, v in self.headers.items():
                if k.lower() in HOP_BY_HOP_HEADERS:
                    continue
                fwd_headers[k] = v

            cl_header = self.headers.get("Content-Length")
            te_header = (self.headers.get("Transfer-Encoding") or "").lower()

            conn.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            for k, v in fwd_headers.items():
                conn.putheader(k, v)
            if "host" not in {k.lower() for k in fwd_headers}:
                conn.putheader("Host", f"{WEBDAV_UPSTREAM_HOST}:{WEBDAV_UPSTREAM_PORT}")

            if cl_header is not None:
                length = int(cl_header)
                conn.endheaders()
                rem = length
                while rem > 0:
                    chunk = self.rfile.read(min(65536, rem))
                    if not chunk:
                        break
                    conn.send(chunk)
                    rem -= len(chunk)
            elif "chunked" in te_header:
                # Read chunked request body and forward with Content-Length
                buf = bytearray()
                while True:
                    line = self.rfile.readline().strip()
                    if not line:
                        break
                    sz = int(line.split(b";", 1)[0], 16)
                    if sz == 0:
                        self.rfile.readline()
                        break
                    buf.extend(self.rfile.read(sz))
                    self.rfile.readline()
                conn.putheader("Content-Length", str(len(buf)))
                conn.endheaders()
                if buf:
                    conn.send(bytes(buf))
            else:
                conn.endheaders()

            resp = conn.getresponse()
            resp_body = resp.read()
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                kl = k.lower()
                if kl in HOP_BY_HOP_HEADERS or kl == "content-length":
                    continue
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            if self.command != "HEAD" and resp_body:
                self.wfile.write(resp_body)
        except Exception as exc:
            self.logger.error("WebDAV proxy error (%s %s): %s", self.command, self.path, exc)
            msg = b"502 Bad Gateway\n"
            self.send_response(502)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(msg)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    # ---------- Authenticated /oppo Handlers ----------

    def _handle_oppo_get(self) -> None:
        user = self._require_auth()
        if not user:
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path in ("/oppo", "/oppo/"):
            body = UPLOAD_PAGE_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return

        if path == "/oppo/api/cursor":
            wm = get_sync_watermarks(self.base_dir)
            self._send_json(200, wm)
            return

        if path == "/oppo/api/status":
            cfg, paths = load_config(self.base_dir)
            st = read_json(paths.state / "status.json", default={}) or {}
            self._send_json(200, {
                "status": "ok",
                "authenticated_user": user,
                "last_oppo_import_id": st.get("last_oppo_import_id", ""),
                "last_oppo_status": st.get("last_oppo_status", ""),
                "last_oppo_imported_local": st.get("last_oppo_imported_local", ""),
                "last_oppo_date_range": st.get("last_oppo_date_range", []),
                "canonical_workouts_total": st.get("canonical_workouts_total", 0),
                "gdrive_status": st.get("gdrive_status", ""),
            })
            return

        if path == "/oppo/api/imports":
            db_path = self.base_dir / "database" / "health_archive.sqlite"
            items: List[Dict[str, Any]] = []
            if db_path.exists():
                conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
                conn.row_factory = sqlite3.Row
                try:
                    ensure_oppo_fusion_schema(conn)
                    rows = conn.execute(
                        "SELECT import_id, original_filename, sha256, export_time, imported_at, "
                        "table_count, succeeded_tables, failed_tables, skipped_tables, row_count, "
                        "date_min, date_max, processing_status, error_message "
                        "FROM oppo_imports ORDER BY imported_at DESC LIMIT 30"
                    ).fetchall()
                    items = [dict(r) for r in rows]
                except Exception:
                    pass
                finally:
                    conn.close()
            self._send_json(200, {"imports": items})
            return

        self._send_json(404, {"error": "Not found"})

    def _handle_oppo_upload(self) -> None:
        user = self._require_auth()
        if not user:
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path not in ("/oppo/api/upload", "/oppo/upload"):
            self._send_json(404, {"error": "Not found"})
            return

        cl_raw = self.headers.get("Content-Length")
        if cl_raw is None:
            self._send_json(411, {"status": "failed", "error_message": "Missing Content-Length"})
            return
        try:
            content_length = int(cl_raw)
        except ValueError:
            self._send_json(400, {"status": "failed", "error_message": "Invalid Content-Length"})
            return
        if content_length <= 0:
            self._send_json(400, {"status": "failed", "error_message": "Empty request body"})
            return
        if content_length > self.max_upload_bytes:
            self._send_json(413, {"status": "failed", "error_message": f"File exceeds max upload limit ({self.max_upload_bytes // (1024*1024)} MB)"})
            return

        ctype = self.headers.get("Content-Type") or ""
        cfg, paths = load_config(self.base_dir)
        paths.ensure_runtime_dirs()

        tmp_path: Optional[Path] = None
        try:
            if ctype.lower().startswith("multipart/form-data"):
                raw_body = self.rfile.read(content_length)
                msg = BytesParser(policy=email_default_policy).parsebytes(
                    f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1") + raw_body
                )
                file_part = None
                meta_part = None
                if msg.is_multipart():
                    for part in msg.iter_parts():
                        pname = part.get_param("name", header="content-disposition")
                        if pname == "file":
                            file_part = part
                        elif pname == "meta":
                            meta_part = part
                if file_part is None:
                    self._send_json(400, {"status": "failed", "error_message": "Missing multipart field 'file'"})
                    return

                # Route 1: Auto incremental chunked sectioned CSV from DBKeyHook (meta contains batch_id)
                if meta_part is not None:
                    meta_raw = (meta_part.get_payload(decode=True) or b"").decode("utf-8", errors="replace").strip()
                    meta_obj = json.loads(meta_raw) if meta_raw else {}
                    if meta_obj.get("batch_id"):
                        payload_bytes = file_part.get_payload(decode=True) or b""
                        fname = _sanitize_upload_filename(file_part.get_filename() or "chunk.csv")
                        qs = urllib.parse.parse_qs(parsed.query)
                        no_upload = qs.get("no_upload", ["0"])[0] in ("1", "true", "yes")
                        res = receive_incremental_chunk(
                            meta=meta_obj,
                            chunk_bytes=payload_bytes,
                            filename=fname,
                            base_dir=self.base_dir,
                            trigger_upload=False,
                        )
                        if not no_upload and res.get("status") in ("success", "partial"):
                            res["cloud_upload"] = {"status": "syncing_background"}
                            def _bg_up_inc(bdir: Path, log: Any) -> None:
                                try:
                                    upload_cloud_dir(base_dir=bdir)
                                except Exception as exc:
                                    log.error("Background Google Drive sync failed: %s", exc)
                            threading.Thread(target=_bg_up_inc, args=(self.base_dir, self.logger), daemon=True).start()
                        http_code = 200 if res.get("status") in ("success", "partial", "duplicate", "chunk_accepted", "chunk_duplicate") else 400
                        self._send_json(http_code, res)
                        return

                # Route 2: Manual browser ZIP / CSV upload
                fname = _sanitize_upload_filename(file_part.get_filename() or "oppo_export.zip")
                ext = Path(fname).suffix.lower()
                if ext not in (".zip", ".csv"):
                    self._send_json(400, {"status": "failed", "error_message": f"仅允许上传 .zip 或 .csv 文件，收到：{ext}"})
                    return
                payload_bytes = file_part.get_payload(decode=True) or b""
                if not payload_bytes:
                    self._send_json(400, {"status": "failed", "error_message": "Uploaded file is empty"})
                    return
                if len(payload_bytes) > self.max_upload_bytes:
                    raise ValueError("Uploaded file exceeds size limit")
                tmp_fd, tmp_str = tempfile.mkstemp(prefix=".up_", suffix=ext, dir=str(paths.oppo_incoming))
                tmp_path = Path(tmp_str)
                with os.fdopen(tmp_fd, "wb") as fout:
                    fout.write(payload_bytes)
            else:
                fname = _sanitize_upload_filename(self.headers.get("X-Filename") or "oppo_export.zip")
                ext = Path(fname).suffix.lower()
                if ext not in (".zip", ".csv"):
                    self._send_json(400, {"status": "failed", "error_message": f"仅允许上传 .zip 或 .csv 文件，收到：{ext}"})
                    return
                tmp_fd, tmp_str = tempfile.mkstemp(prefix=".up_", suffix=ext, dir=str(paths.oppo_incoming))
                tmp_path = Path(tmp_str)
                with os.fdopen(tmp_fd, "wb") as fout:
                    rem = content_length
                    while rem > 0:
                        chunk = self.rfile.read(min(256 * 1024, rem))
                        if not chunk:
                            break
                        fout.write(chunk)
                        rem -= len(chunk)

            # Never executable
            try:
                os.chmod(tmp_path, 0o640)
            except OSError:
                pass

            # Move atomically into incoming/ with sanitized original name
            staged = paths.oppo_incoming / fname
            if staged.exists():
                staged = paths.oppo_incoming / f"{int(time.time())}_{fname}"
            os.replace(tmp_path, staged)
            tmp_path = None

            qs = urllib.parse.parse_qs(parsed.query)
            no_upload = qs.get("no_upload", ["0"])[0] in ("1", "true", "yes")
            # Run validation + archive + SQLite + fusion + local export synchronously (~15s, well under Cloudflare 100s limit),
            # then kick off Google Drive rclone sync asynchronously so HTTP never hits Cloudflare 524.
            res = import_specific_file(staged, base_dir=self.base_dir, trigger_upload=False)
            if not no_upload and res.get("status") in ("success", "partial"):
                res["cloud_upload"] = {"status": "syncing_background"}
                def _bg_upload(bdir: Path, log: Any) -> None:
                    try:
                        upload_cloud_dir(base_dir=bdir)
                    except Exception as exc:
                        log.error("Background Google Drive sync failed (hourly timer will retry): %s", exc)
                threading.Thread(target=_bg_upload, args=(self.base_dir, self.logger), daemon=True).start()
            http_code = 200 if res.get("status") in ("success", "partial", "duplicate") else 400
            self._send_json(http_code, res)
        except Exception as exc:
            self.logger.error("OPPO upload handler error: %s", exc)
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            self._send_json(400, {"status": "failed", "error_message": str(exc)})

    # ---------- HTTP Method Dispatch ----------

    def _dispatch(self) -> None:
        if self._is_oppo_path():
            if self.command in ("GET", "HEAD"):
                self._handle_oppo_get()
            elif self.command == "POST":
                self._handle_oppo_upload()
            else:
                self._send_json(405, {"error": "Method not allowed"})
        else:
            self._proxy_to_webdav()

    do_GET = _dispatch
    do_HEAD = _dispatch
    do_POST = _dispatch
    do_PUT = _dispatch
    do_DELETE = _dispatch
    do_OPTIONS = _dispatch
    do_PROPFIND = _dispatch
    do_PROPPATCH = _dispatch
    do_MKCOL = _dispatch
    do_MOVE = _dispatch
    do_COPY = _dispatch
    do_LOCK = _dispatch
    do_UNLOCK = _dispatch


class ThreadingGatewayServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    base_dir = get_base_dir()
    cfg, paths = load_config(base_dir)
    paths.ensure_runtime_dirs()
    logger = get_logger("health.gateway", paths)

    UnifiedGatewayHandler.auth = HtpasswdAuth(
        paths.config / "webdav.htpasswd",
        bearer_token_path=paths.config / "oppo_sync.token",
    )
    UnifiedGatewayHandler.base_dir = base_dir
    UnifiedGatewayHandler.max_upload_bytes = int(cfg["ingest"].get("max_zip_mb", 200)) * 1024 * 1024
    UnifiedGatewayHandler.logger = logger

    httpd = ThreadingGatewayServer((GATEWAY_HOST, GATEWAY_PORT), UnifiedGatewayHandler)
    logger.info(
        "HealthBridge unified gateway listening on %s:%d (WebDAV upstream %s:%d, OPPO UI at /oppo/)",
        GATEWAY_HOST, GATEWAY_PORT, WEBDAV_UPSTREAM_HOST, WEBDAV_UPSTREAM_PORT,
    )
    httpd.serve_forever()


if __name__ == "__main__":
    main()
