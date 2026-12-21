#!/usr/bin/env python3
"""TChat — user & directory tools (read-only).

Endpoints verified from authenticated traffic capture.

Usage:
  python users.py me                         # current user profile  (GET /user/me)
  python users.py setting                    # user settings         (GET /user/setting)
  python users.py search [--q TEXT] [--group GROUP_ID] [--limit N] [--page N]
                                             # directory search      (GET /user/search)
  python users.py lookup --ids ID1,ID2       # batch lookup by id    (POST /user/search)
  python users.py find ACC [ACC ...] [--fields ...]
                                             # tìm người theo account cty (chungtv8 / chungtv8@fpt.com):
                                             # khớp CHÍNH XÁC username/email (POST /user/search), không thấy
                                             # ⇒ gợi ý gần đúng (GET /user/search?q=)
  python users.py server-key                 # E2E server RSA key    (GET /key-manager/rsa/get-server-key)
"""

import argparse
import sys

import client
import config


def get_me() -> dict:
    r = client.api_get("/user/me")
    client.check_error(r, "get_me")
    return r


def get_user_setting() -> dict:
    r = client.api_get("/user/setting")
    client.check_error(r, "get_user_setting")
    return r


def search_users(q=None, group_id=None, limit=30, page=1) -> dict:
    r = client.api_get("/user/search",
                       {"q": q, "groupId": group_id, "limit": limit, "page": page})
    client.check_error(r, "search_users")
    return r


def lookup_users(ids, fields=None) -> dict:
    """Batch-resolve users by _id (read-only). Verified body shape from traffic."""
    id_list = ids if isinstance(ids, list) else [s for s in str(ids).split(",") if s]
    payload = {
        "id": "_id",
        "value": id_list,
        "fields": fields or ["_id", "displayName", "avatar", "username",
                             "department", "nickname"],
    }
    r = client.api_post("/user/search", payload)
    client.check_error(r, "lookup_users")
    return r


_FIND_FIELDS = ["_id", "displayName", "username", "email", "department", "nickname"]


def _exact(key, values, fields):
    if not values:
        return []
    r = client.api_post("/user/search", {"id": key, "value": values, "fields": fields})
    if not isinstance(r, dict) or r.get("error"):
        return []
    return r.get("items") or []


def find_by_account(accounts, fields=None, suggest=5) -> dict:
    """Tìm người theo account công ty. Mỗi phần tử: 'chungtv8' (username) hoặc 'chungtv8@fpt.com' (email),
    không phân biệt hoa thường. Trả {"found": [...], "missing": [{"account", "suggestions"}]}; mỗi người có
    "account" (giá trị đã hỏi) + "mention" [displayName, _id] dùng thẳng cho send.with_mentions.
    Lưu ý: GET /user/search?q= KHÔNG trả chính mình — khớp chính xác (POST) thì có."""
    fields = fields or _FIND_FIELDS
    wanted = []
    for a in accounts:
        for x in str(a).replace(";", ",").split(","):
            x = x.strip().lower().lstrip("@")
            if x and x not in wanted:
                wanted.append(x)
    emails = [a for a in wanted if "@" in a]
    users = [a for a in wanted if "@" not in a]
    hits = _exact("username", users, fields) + _exact("email", emails, fields)
    by_user = {(u.get("username") or "").lower(): u for u in hits}
    by_mail = {(u.get("email") or "").lower(): u for u in hits}

    # email không khớp ⇒ thử phần trước @ như username (mail cty = <username>@fpt.com)
    retry = [a.split("@")[0] for a in emails if a not in by_mail and a.split("@")[0] not in by_user]
    for u in _exact("username", retry, fields):
        by_user[(u.get("username") or "").lower()] = u

    found, missing = [], []
    for a in wanted:
        u = by_mail.get(a) or by_user.get(a) or by_user.get(a.split("@")[0])
        if u:
            found.append({"account": a, **u, "mention": [u.get("displayName"), u.get("_id")]})
            continue
        sug = []
        if suggest:
            r = client.api_get("/user/search", {"q": a.split("@")[0], "limit": suggest})
            for c in (r.get("users") or []) if isinstance(r, dict) else []:
                sug.append({k: c.get(k) for k in ("_id", "displayName", "username", "email", "department")})
        missing.append({"account": a, "suggestions": sug})
    return {"found": found, "missing": missing}


def get_server_rsa_key() -> dict:
    r = client.api_get("/key-manager/rsa/get-server-key")
    client.check_error(r, "get_server_rsa_key")
    return r


if __name__ == "__main__":
    missing = config.validate()
    if missing:
        print(f"[ERROR] Missing config: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(0)

    cmd = sys.argv[1]
    if cmd == "me":
        client.print_json(get_me())
    elif cmd == "setting":
        client.print_json(get_user_setting())
    elif cmd == "search":
        p = argparse.ArgumentParser(prog="users.py search")
        p.add_argument("--q", default=None)
        p.add_argument("--group", dest="group_id", default=None)
        p.add_argument("--limit", type=int, default=30)
        p.add_argument("--page", type=int, default=1)
        a = p.parse_args(sys.argv[2:])
        client.print_json(search_users(a.q, a.group_id, a.limit, a.page))
    elif cmd == "lookup":
        p = argparse.ArgumentParser(prog="users.py lookup")
        p.add_argument("--ids", required=True, help="Comma-separated user _id values")
        a = p.parse_args(sys.argv[2:])
        client.print_json(lookup_users(a.ids))
    elif cmd == "find":
        p = argparse.ArgumentParser(prog="users.py find")
        p.add_argument("accounts", nargs="+", help="username hoặc email cty; có thể phân tách bằng dấu phẩy")
        p.add_argument("--no-suggest", dest="suggest", action="store_const", const=0, default=5,
                       help="không gợi ý gần đúng cho account không khớp")
        a = p.parse_args(sys.argv[2:])
        r = find_by_account(a.accounts, suggest=a.suggest)
        client.print_json(r)
        sys.exit(1 if r["missing"] and not r["found"] else 0)
    elif cmd == "server-key":
        client.print_json(get_server_rsa_key())
    else:
        print(f"Unknown command: {cmd}\n", file=sys.stderr)
        print(__doc__)
        sys.exit(1)
