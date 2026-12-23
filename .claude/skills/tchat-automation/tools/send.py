#!/usr/bin/env python3
"""TChat — send a chat message over the SocketCluster realtime socket.

Protocol (verified from a captured WebSocket session):
  - connect <FCHAT_WS_URL in .env>
    with header  Sec-WebSocket-Protocol: <JWT access token>
    and          Origin: <FCHAT_WEB_ORIGIN in .env>
  - server sends {"type":"Connected"}
  - send: {"type":"message","data":{
             "requestId": <uuid>, "content": <text>, "groupId": <id>,
             "groupType": <TYPE>, "type": "TEXT", "metadata": {},
             "senderId": <my user id> }}
  - server echoes the message back (with messageIdInc) -> delivery confirmed.

END-TO-END ENCRYPTION: groupType PRIVATE/SAVED ⇒ `content` is encrypted to the SERVER public key
(crypto.encrypt_for_server, same as the web client); server re-encrypts per recipient. --encrypt auto|on|off.

⚠️  This sends a real message visible to real people. Dry-run by default; pass
--yes only after the user explicitly confirms.

Recall (delete for everyone) — verified WS frame:
  {"type":"message","data":{"requestId":<uuid>,"type":"ALL_DELETE","groupId":<id>,
     "senderId":<my id>,"metadata":{"allDelete":{"refs":[{"refId":<messageIdInc>}]}}}}
  server replies type "DELETED" with isDeletedForAll:true.

Reply (trả lời một tin cụ thể) — verified 21/12 from the web client bundle + stored messages:
  the frame carries "refId": <messageIdInc of the target> and metadata.isReply=true; the server
  fills metadata.refMessage itself. Lấy messageIdInc bằng `messages.py list <gid>`.

File/ảnh đính kèm — REST presign → PUT S3 → callback (see attach.py); server tạo tin FILE/MEDIA.

Usage:
  python send.py text   --group GROUP_ID --content "hello" [--reply-to INC] [--mention ACC ...] [--group-type TYPE] [--yes]
  python send.py file   --group GROUP_ID --path F [--path F2 ...] [--caption "..."] [--reply-to INC]
                        [--kind auto|FILE|IMAGE] [--yes]
  python send.py recall --group GROUP_ID --inc MESSAGE_ID_INC [--yes]
"""

import argparse
import json
import runpy
import sys
import uuid
from pathlib import Path

try:
    import crypto  # cần `cryptography` — chỉ bắt buộc khi gửi vào nhóm mã hoá
except Exception:  # noqa: BLE001
    crypto = None
import client
import config
import tokens
import ws_client


def _resolve_sender_id() -> str:
    r = client.api_get("/user/me")
    client.check_error(r, "get_me(for send)")
    return r.get("id")


def _resolve_group_type(group_id: str):
    """Best-effort: read group detail and pull a groupType/type field."""
    r = client.api_get(f"/group-management/group/{group_id}")
    if isinstance(r, dict) and not r.get("error"):
        for k in ("groupType", "type"):
            if r.get(k):
                return r[k], r
    return None, r


def build_frame(group_id, content, sender_id, group_type, request_id=None,
                metadata=None, reply_to=None) -> dict:
    metadata = dict(metadata or {})
    if reply_to is not None:
        metadata["isReply"] = True
    frame = {
        "type": "message",
        "data": {
            "requestId": request_id or str(uuid.uuid4()),
            "content": content,
            "groupId": group_id,
            "groupType": group_type,
            "type": "TEXT",
            "metadata": metadata,
            "senderId": sender_id,
        },
    }
    if reply_to is not None:
        frame["data"]["refId"] = int(reply_to)
    return frame


def find_message(group_id, inc, limit=100):
    """Best-effort: tin có messageIdInc == inc trong `limit` tin gần nhất (để xem trước tin được trả lời)."""
    r = client.api_get(f"/message-query/group/{group_id}/message", {"limit": limit})
    if not isinstance(r, dict) or r.get("error"):
        return None
    for m in (r.get("regulars") or []) + (r.get("pins") or []):
        if m.get("messageIdInc") == int(inc):
            return m
    return None


def group_looks_encrypted(group_id, limit=20):
    """True nếu tin TEXT gần nhất có nội dung là ciphertext (nhóm E2E). Đo 21/12 ở Saved Messages: text/chú thích
    plaintext bị server bỏ IM LẶNG (callback vẫn ok, không có tin); file/ảnh không chú thích vẫn gửi được.
    None = không biết (không đọc được / chưa có tin TEXT)."""
    try:
        import crypto
    except Exception:  # noqa: BLE001
        return None
    r = client.api_get(f"/message-query/group/{group_id}/message", {"limit": limit})
    if not isinstance(r, dict) or r.get("error"):
        return None
    texts = [m.get("content") for m in r.get("regulars") or [] if m.get("type") == "TEXT" and m.get("content")]
    if not texts:
        return None
    return sum(1 for t in texts if crypto.looks_encrypted(t)) * 2 > len(texts)


def _preview_of(m):
    if not m:
        return None
    files = [f.get("name") for k in ("files", "medias") for f in ((m.get("metadata") or {}).get(k) or [])]
    content = m.get("content") or ""
    try:
        import crypto
        content = crypto.decrypt_if_needed(content) if content else content
    except Exception:  # noqa: BLE001
        pass
    return {"messageIdInc": m.get("messageIdInc"), "type": m.get("type"),
            "sender": ((m.get("user") or {}).get("displayName") or m.get("senderId")),
            "content": content[:200], "files": files}


def _u16(text: str) -> int:
    """Length in UTF-16 code units — what the server (JavaScript) counts for mention offset/length. A code-point
    offset is wrong after any emoji outside the BMP ('🤖' = 2 units): such a frame is silently dropped, no echo
    (seen live 31/10: every card with an inline mention after '🤖 [' went unconfirmed)."""
    return len(text.encode("utf-16-le")) // 2


def with_mentions_prefix(body, people):
    """Prefix `body` with inline @mentions and return (content, metadata).

    `people` = list of (display_name, user_id); entries with a falsy id/name are
    skipped (text-only, no ping). Verified wire format (see SKILL.md): the literal
    '@<displayName>' sits in `content`, and metadata.mentions carries
    {userId, target, length, offset} where `offset` is the UTF-16 index of '@'
    in content and `length` = UTF-16 length of '@' + displayName. Use 'EVERYONE' as the id to
    tag @All.
    """
    tokens, mentions, offset = [], [], 0
    for name, uid in people:
        if not name or not uid:
            continue
        tok = f"@{name}"
        mentions.append({"userId": uid, "target": name,
                         "length": _u16(tok), "offset": offset})
        tokens.append(tok)
        offset += _u16(tok) + 1   # +1 for the space separating tokens / body
    if not mentions:
        return body, {}
    content = " ".join(tokens) + (f" {body}" if body else "")
    return content, {"mentions": mentions}


def with_mentions(text, people):
    """Mentions INLINE where they appear (group-workboard §4.3): every '@<displayName>' of `people` found in
    `text` gets a metadata.mentions entry at its UTF-16 offset. Returns (text, metadata). Longer names
    win over a shorter one they contain ('@Anh Tuan' is not also '@Anh'); people not found are not pinged."""
    mentions, taken = [], []
    for name, uid in sorted((p for p in people if p[0] and p[1]), key=lambda p: -len(p[0])):
        tok, start = f"@{name}", 0
        while True:
            i = text.find(tok, start)
            if i < 0:
                break
            start = i + len(tok)
            if any(a < start and i < b for a, b in taken):
                continue
            taken.append((i, start))
            mentions.append({"userId": uid, "target": name, "length": _u16(tok), "offset": _u16(text[:i])})
    mentions.sort(key=lambda m: m["offset"])
    return text, ({"mentions": mentions} if mentions else {})


def _outbox():
    runpy.run_path(str(Path(__file__).resolve().parents[2] / "_runtime" / "bootstrap.py"))["activate"]()
    from agent_skill_toolkit.core import board_store
    return board_store.Board()


def send_text(group_id, content, group_type=None, sender_id=None, timeout=10,
              metadata=None, request_id=None, card_id="", reply_to=None, encrypt=None) -> dict:
    """Send one TEXT message. The toolkit posts from the OWNER's account, so the message is written to the
    outbox (board_store) BEFORE the socket opens — the group watcher then knows it is the bot's, not a
    command the owner typed. No outbox = nothing is sent (fail closed)."""
    sender_id = sender_id or _resolve_sender_id()
    if not group_type:
        group_type, _ = _resolve_group_type(group_id)
    if not group_type:
        return {"error": True, "status": 0,
                "message": "could not resolve groupType; pass --group-type explicitly"}

    wire = content
    if encrypt is None:
        encrypt = str(group_type or "").upper() in ("PRIVATE", "SAVED")
    if encrypt and content and crypto is None:
        return {"error": True, "status": 0, "message": "nhóm mã hoá nhưng thiếu thư viện cryptography — không gửi"}
    if encrypt and content:
        try:
            wire = crypto.encrypt_for_server(content)
        except Exception as e:  # noqa: BLE001
            return {"error": True, "status": 0, "message": f"mã hoá E2E lỗi — không gửi: {e}"}
    frame = build_frame(group_id, wire, sender_id, group_type, request_id=request_id, metadata=metadata,
                        reply_to=reply_to)
    req_id = frame["data"]["requestId"]
    try:
        board = _outbox()
        board.outbox_begin(group_id, content, req_id, card_id)
    except Exception as e:  # noqa: BLE001
        return {"error": True, "status": 0, "message": f"outbox unavailable — message not sent: {e}"}

    try:
        ws = ws_client.WebSocket(
            config.ws_url(),
            subprotocols=tokens.ws_subprotocols(),
            origin=config.web_origin(),
            timeout=timeout,
            verify=config.verify_ssl(),
        )
    except BaseException as e:
        board.outbox_done(req_id, "failed", error=f"connect: {e}")    # nothing left the machine
        board.close()
        raise
    state, inc = "uncertain", None
    try:
        ws.send_text(json.dumps(frame))
        # read frames briefly to catch the echo confirming our requestId
        confirmed = None
        for _ in range(40):
            try:
                msg = ws.recv()
            except Exception:
                break
            if msg is None:
                break
            try:
                obj = json.loads(msg) if isinstance(msg, str) else None
            except Exception:
                obj = None
            if isinstance(obj, dict):
                d = obj.get("data") or {}
                if isinstance(d, dict) and d.get("requestId") == req_id and d.get("messageIdInc"):
                    confirmed = obj
                    break
        state = "sent" if confirmed else "unconfirmed"
        inc = ((confirmed or {}).get("data") or {}).get("messageIdInc")
        return {
            "sent": True,
            "requestId": req_id,
            "encrypted": wire != content,
            "confirmed": bool(confirmed),
            "echo": confirmed,
        }
    finally:
        ws.close()
        try:
            board.outbox_done(req_id, state, message_inc=inc)
        finally:
            board.close()


def send_file(group_id, paths, caption=None, reply_to=None, kind="auto", card_id="") -> dict:
    """[WRITE] Gửi file/ảnh (REST presign, attach.py). Ảnh cùng lô → MỘT tin MEDIA, `caption` hiển thị cùng ảnh;
    file khác → MỘT tin FILE, `caption` (nếu có) gửi thành tin TEXT ngay sau (server bỏ content của tin FILE).
    Trộn ảnh + file ⇒ 2 tin. Mỗi tin vào outbox trước khi gửi (như send_text) để group_watch biết là của bot."""
    import attach
    files = []
    for p in paths:
        d = attach.describe(p, kind)
        if d.get("error"):
            return d
        files.append(d)
    batches = [[f for f in files if f["kind"] == k] for k in ("IMAGE", "FILE")]
    results, caption_left = [], caption
    for batch in (b for b in batches if b):
        is_media = batch[0]["kind"] == "IMAGE"
        content = caption_left if is_media else None
        req_id = str(uuid.uuid4())
        try:
            board = _outbox()
            board.outbox_begin(group_id, content or "[file] " + ", ".join(f["fileName"] for f in batch), req_id, card_id)
        except Exception as e:  # noqa: BLE001
            return {"error": True, "status": 0, "message": f"outbox unavailable — file not sent: {e}",
                    "results": results}
        state = "failed"
        try:
            r = attach.upload_and_send(group_id, batch, content=content, reply_to=reply_to, request_id=req_id)
            state = "sent" if r.get("sent") else "failed"
        finally:
            try:
                board.outbox_done(req_id, state, error="" if state == "sent" else "upload failed")
            finally:
                board.close()
        results.append(r)
        if r.get("error"):
            return {"error": True, "status": r.get("status", 0), "message": r.get("message"), "results": results}
        if is_media:
            caption_left = None
    if caption_left:
        results.append(send_text(group_id, caption_left, card_id=card_id))
    return {"sent": all(r.get("sent") for r in results), "results": results}


def recall_message(group_id, message_id_inc, sender_id=None, timeout=10) -> dict:
    """[WRITE] Recall (delete for everyone) a message via WS ALL_DELETE."""
    sender_id = sender_id or _resolve_sender_id()
    req_id = str(uuid.uuid4())
    frame = {"type": "message", "data": {
        "requestId": req_id, "type": "ALL_DELETE", "groupId": group_id,
        "senderId": sender_id,
        "metadata": {"allDelete": {"refs": [{"refId": int(message_id_inc)}]}},
    }}
    ws = ws_client.WebSocket(config.ws_url(), subprotocols=tokens.ws_subprotocols(config.ws_token()),
                             origin=config.web_origin(), timeout=timeout,
                             verify=config.verify_ssl())
    try:
        ws.send_text(json.dumps(frame))
        for _ in range(40):
            try:
                msg = ws.recv()
            except Exception:
                break
            if msg is None:
                break
            try:
                obj = json.loads(msg) if isinstance(msg, str) else None
            except Exception:
                obj = None
            if isinstance(obj, dict):
                d = obj.get("data") or {}
                if d.get("messageIdInc") == int(message_id_inc) and d.get("type") == "DELETED":
                    return {"recalled": True, "messageIdInc": int(message_id_inc),
                            "isDeletedForAll": d.get("isDeletedForAll")}
                if d.get("requestId") == req_id and d.get("error"):
                    return {"error": True, "status": 0, "message": d.get("message")}
        return {"recalled": False, "messageIdInc": int(message_id_inc),
                "note": "no DELETED confirmation received"}
    finally:
        ws.close()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(0)
    cmd = sys.argv[1]

    if cmd == "recall":
        missing = config.validate()
        if missing:
            print(f"[ERROR] Missing config: {', '.join(missing)}", file=sys.stderr)
            sys.exit(1)
        p = argparse.ArgumentParser(prog="send.py recall")
        p.add_argument("--group", dest="group_id", required=True)
        p.add_argument("--inc", dest="inc", type=int, required=True, help="messageIdInc to recall")
        p.add_argument("--sender", dest="sender_id", default=None)
        p.add_argument("--yes", action="store_true", help="actually recall; omit for dry-run")
        a = p.parse_args(sys.argv[2:])
        if not a.yes:
            print(f"[DRY-RUN] Would recall (delete for everyone) messageIdInc={a.inc} "
                  f"in group {a.group_id}. Re-run with --yes.", file=sys.stderr)
            sys.exit(0)
        client.print_json(recall_message(a.group_id, a.inc, a.sender_id))
    elif cmd == "text":
        missing = config.validate()
        if missing:
            print(f"[ERROR] Missing config: {', '.join(missing)}", file=sys.stderr)
            sys.exit(1)
        p = argparse.ArgumentParser(prog="send.py text")
        p.add_argument("--group", dest="group_id", required=True)
        p.add_argument("--content", required=True)
        p.add_argument("--group-type", dest="group_type", default=None,
                       help="e.g. SUPER_PRIVATE / PRIVATE / PUBLIC (auto-detected if omitted)")
        p.add_argument("--sender", dest="sender_id", default=None, help="my user id (default: /user/me)")
        p.add_argument("--reply-to", dest="reply_to", type=int, default=None,
                       help="messageIdInc của tin cần trả lời (messages.py list <gid>)")
        p.add_argument("--mention", action="append", default=[],
                       help="tag người theo account cty (username/email), lặp lại hoặc phân tách bằng dấu phẩy")
        p.add_argument("--encrypt", default="auto", choices=["auto", "on", "off"],
                       help="auto: mã hoá khi groupType PRIVATE/SAVED (như web); on/off: ép")
        p.add_argument("--yes", action="store_true", help="actually send; omit for dry-run")
        a = p.parse_args(sys.argv[2:])
        enc = {"auto": None, "on": True, "off": False}[a.encrypt]
        meta = None
        if a.mention:
            import users
            fr = users.find_by_account(a.mention)
            if fr["missing"]:
                client.print_json({"error": True, "status": 0, "message": "không tìm thấy account để tag",
                                   "missing": fr["missing"]})
                sys.exit(1)
            a.content, meta = with_mentions_prefix(a.content, [tuple(u["mention"]) for u in fr["found"]])

        if not a.yes:
            sender = a.sender_id or "<resolved from /user/me at send time>"
            gtype = a.group_type or "<auto-detected from group detail>"
            preview = build_frame(a.group_id, a.content, sender, gtype, metadata=meta, reply_to=a.reply_to)
            if a.reply_to is not None:
                preview["replyingTo"] = _preview_of(find_message(a.group_id, a.reply_to)) or \
                    f"(không thấy tin #{a.reply_to} trong 100 tin gần nhất — kiểm lại số)"
            print("[DRY-RUN] No message sent. Re-run with --yes to send this frame:",
                  file=sys.stderr)
            gt = a.group_type or _resolve_group_type(a.group_id)[0]
            will = (str(gt or '').upper() in ('PRIVATE', 'SAVED')) if enc is None else enc
            print(f"[DRY-RUN] groupType={gt} → content sẽ gửi {'MÃ HOÁ E2E (server key)' if will else 'PLAINTEXT'}"
                  " (--encrypt auto|on|off để ép).", file=sys.stderr)
            client.print_json(preview)
            sys.exit(0)

        if enc is None and str(a.group_type or _resolve_group_type(a.group_id)[0] or '').upper() not in ('PRIVATE', 'SAVED') \
                and group_looks_encrypted(a.group_id):
            client.print_json({"error": True, "status": 0, "message":
                               "tin gần nhất là ciphertext nhưng groupType không thuộc loại mã hoá — kiểm lại; "
                               "muốn gửi mã hoá thì thêm --encrypt on"})
            sys.exit(1)
        client.print_json(send_text(a.group_id, a.content, a.group_type, a.sender_id, metadata=meta,
                                    reply_to=a.reply_to, encrypt=enc))
    elif cmd == "file":
        missing = config.validate()
        if missing:
            print(f"[ERROR] Missing config: {', '.join(missing)}", file=sys.stderr)
            sys.exit(1)
        import attach
        p = argparse.ArgumentParser(prog="send.py file")
        p.add_argument("--group", dest="group_id", required=True)
        p.add_argument("--path", dest="paths", action="append", required=True, help="lặp lại để gửi nhiều file")
        p.add_argument("--caption", default=None, help="chú thích (ảnh: hiện cùng ảnh; file: tin TEXT ngay sau)")
        p.add_argument("--reply-to", dest="reply_to", type=int, default=None, help="messageIdInc của tin cần trả lời")
        p.add_argument("--kind", default="auto", choices=["auto", "FILE", "IMAGE"],
                       help="auto: ảnh → IMAGE, còn lại → FILE")
        p.add_argument("--yes", action="store_true", help="actually send; omit for dry-run")
        a = p.parse_args(sys.argv[2:])
        if not a.yes:
            plan = [attach.describe(x, a.kind) for x in a.paths]
            out = {"dryRun": True, "group": a.group_id, "files": plan, "caption": a.caption,
                   "replyTo": a.reply_to}
            if a.reply_to is not None:
                out["replyingTo"] = _preview_of(find_message(a.group_id, a.reply_to)) or \
                    f"(không thấy tin #{a.reply_to} trong 100 tin gần nhất — kiểm lại số)"
            print("[DRY-RUN] Chưa gửi. Thêm --yes để gửi. File KHÔNG mã hoá E2E.", file=sys.stderr)
            client.print_json(out)
            sys.exit(1 if any(x.get("error") for x in plan) else 0)
        if a.caption and group_looks_encrypted(a.group_id):
            client.print_json({"error": True, "status": 0, "message":
                               "nhóm đang mã hoá E2E — chú thích plaintext sẽ bị bỏ im lặng; gửi lại không --caption"})
            sys.exit(1)
        r = send_file(a.group_id, a.paths, a.caption, a.reply_to, a.kind)
        client.print_json(r)
        sys.exit(1 if r.get("error") else 0)
    else:
        print(f"Unknown command: {cmd}\n", file=sys.stderr)
        print(__doc__)
        sys.exit(1)
