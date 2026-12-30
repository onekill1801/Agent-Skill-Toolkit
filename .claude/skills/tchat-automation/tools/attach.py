#!/usr/bin/env python3
"""TChat — gửi file/ảnh đính kèm (luồng presign của web client, đã xác minh 21/12).

Ba bước, đều qua REST (không qua WS):
  1. POST {base}/storage/upload/{groupId}/presign
       {"requestId", "items":[{"itemRequestId","fileName","contentType","fileSize","kind"}],
        "content"?, "refId"?, "metadata"?:{"isReply":true}}
     → data.items[]: {itemRequestId, path, upload:{url,method,headers,expiresIn}, signature, thumbnailUpload}
  2. PUT file lên upload.url (S3 ký sẵn, đúng headers server trả, KHÔNG gửi Bearer).
  3. POST {base}/storage/upload/{groupId}/presign/callback {"requestId","items":[{"signature"}]}
     → data.items[] (xong) / data.failed[]. Server TỰ tạo tin FILE/MEDIA (không cần frame WS).

kind: FILE (mọi loại) · IMAGE (ảnh — tin ra type MEDIA; `content` thành chú thích hiển thị cùng ảnh).
Với FILE server bỏ `content` (đo 21/12: tin ra content=null) ⇒ chú thích của file gửi thành tin TEXT riêng.
Trả lời một tin: thêm `refId=<messageIdInc>` + `metadata.isReply=true` (giống web client).
Giới hạn web client: 200 MB/file. Video chưa hỗ trợ (web client cần thumbnail riêng).

File KHÔNG được mã hoá E2E — ai có URL storage và quyền vào nhóm đều tải được.
"""

import mimetypes
import os
import struct
import urllib.error
import urllib.request
import uuid

import client

MAX_BYTES = 200 * 1024 * 1024
_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"}


def guess_kind(path: str, content_type: str) -> str:
    return "IMAGE" if content_type in _IMAGE_TYPES else "FILE"


def image_size(path: str):
    """(width, height) của PNG/GIF/BMP/WebP/JPEG bằng stdlib; không đọc được ⇒ None. Server bắt buộc 2 trường
    này với kind IMAGE (400 "width is required" nếu thiếu)."""
    with open(path, "rb") as f:
        head = f.read(64)
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", head[16:24])
        if head[:6] in (b"GIF87a", b"GIF89a"):
            return struct.unpack("<HH", head[6:10])
        if head[:2] == b"BM":
            w, h = struct.unpack("<ii", head[18:26])
            return w, abs(h)
        if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            fmt = head[12:16]
            if fmt == b"VP8 ":
                w, h = struct.unpack("<HH", head[26:30])
                return w & 0x3FFF, h & 0x3FFF
            if fmt == b"VP8L":
                b = head[21:25]
                return 1 + (((b[1] & 0x3F) << 8) | b[0]), 1 + (((b[3] & 0xF) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
            if fmt == b"VP8X":
                return 1 + int.from_bytes(head[24:27], "little"), 1 + int.from_bytes(head[27:30], "little")
            return None
        if head[:2] == b"\xff\xd8":
            f.seek(2)
            while True:
                m = f.read(2)
                if len(m) < 2 or m[0] != 0xFF:
                    return None
                if m[1] in (0xD8, 0x01) or 0xD0 <= m[1] <= 0xD7:
                    continue
                ln = struct.unpack(">H", f.read(2))[0]
                if m[1] in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">xHH", f.read(5))
                    return w, h
                f.seek(ln - 2, 1)
    return None


def describe(path: str, kind: str = "auto") -> dict:
    """Kiểm file + suy ra contentType/kind. Lỗi ⇒ {"error": True, ...}."""
    if not os.path.isfile(path):
        return {"error": True, "status": 0, "message": f"không thấy file: {path}"}
    size = os.path.getsize(path)
    if size == 0:
        return {"error": True, "status": 0, "message": f"file rỗng: {path}"}
    if size > MAX_BYTES:
        return {"error": True, "status": 0, "message": f"file > 200 MB: {path} ({size} B)"}
    ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
    if ctype.startswith("video/"):
        return {"error": True, "status": 0, "message": f"video chưa hỗ trợ (cần thumbnail): {path}"}
    k = guess_kind(path, ctype) if kind == "auto" else kind
    d = {"path": path, "fileName": os.path.basename(path), "contentType": ctype, "fileSize": size, "kind": k}
    if k == "IMAGE":
        wh = image_size(path)
        if not wh:
            return {"error": True, "status": 0,
                    "message": f"không đọc được kích thước ảnh (gửi dạng file: --kind FILE): {path}"}
        d["width"], d["height"] = wh
    return d


def _put(upload: dict, path: str, timeout=120) -> None:
    with open(path, "rb") as f:
        data = f.read()
    req = urllib.request.Request(upload["url"], data=data, method=upload.get("method") or "PUT",
                                 headers=upload.get("headers") or {})
    with urllib.request.urlopen(req, context=client._ssl_ctx(), timeout=timeout) as r:
        if not 200 <= r.status < 300:
            raise RuntimeError(f"S3 PUT status {r.status}")


def upload_and_send(group_id: str, files: list, content=None, reply_to=None, request_id=None) -> dict:
    """[WRITE] Gửi các file `files` (kết quả describe(), cùng kind) thành MỘT tin vào nhóm.

    Một requestId cho cả lô (web client gửi album ảnh như vậy). Trả {"sent", "requestId", "done", "failed"}.
    """
    req_id = request_id or str(uuid.uuid4())
    items = []
    for f in files:
        f["itemRequestId"] = str(uuid.uuid4())
        item = {"itemRequestId": f["itemRequestId"], "fileName": f["fileName"],
                "contentType": f["contentType"], "fileSize": f["fileSize"], "kind": f["kind"]}
        if f["kind"] == "IMAGE":
            item["width"], item["height"] = f["width"], f["height"]
        items.append(item)
    body = {"requestId": req_id, "items": items}
    if content:
        body["content"] = content
    if reply_to is not None:
        body["refId"] = int(reply_to)
        body["metadata"] = {"isReply": True}

    r = client.api_post(f"/storage/upload/{group_id}/presign", body)
    if r.get("error"):
        return r
    presigned = {i.get("itemRequestId"): i for i in ((r.get("data") or {}).get("items") or [])}

    failed, sigs = [], []
    for f in files:
        p = presigned.get(f["itemRequestId"])
        if not p or not p.get("upload") or not p.get("signature"):
            failed.append({"file": f["fileName"], "reason": "PRESIGN_MISSING"})
            continue
        try:
            _put(p["upload"], f["path"])
            sigs.append({"signature": p["signature"]})
        except (urllib.error.URLError, OSError, RuntimeError) as e:
            failed.append({"file": f["fileName"], "reason": f"PUT_FAILED: {e}"})
    if not sigs:
        return {"error": True, "status": 0, "message": "không file nào tải lên được", "failed": failed,
                "requestId": req_id}

    cb = client.api_post(f"/storage/upload/{group_id}/presign/callback", {"requestId": req_id, "items": sigs})
    if cb.get("error"):
        cb["requestId"] = req_id
        return cb
    data = cb.get("data") or {}
    failed += [{"itemRequestId": x.get("itemRequestId"), "reason": x.get("reason")} for x in data.get("failed") or []]
    return {"sent": bool(data.get("items")), "requestId": req_id,
            "done": [{"path": x.get("path"), "size": x.get("size")} for x in data.get("items") or []],
            "failed": failed}
