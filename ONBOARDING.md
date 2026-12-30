# Onboarding: cài Agent-Skill-Toolkit cho thành viên nhóm

> **Dành cho agent (Claude Code) của thành viên.** Làm lần lượt từng bước, báo kết quả mỗi bước cho người dùng.
> Chỗ ghi **[NGƯỜI LÀM]** thì dừng lại, hướng dẫn người dùng tự làm, chờ họ xác nhận rồi mới đi tiếp.
> Hướng dẫn đầy đủ cho người đọc: `docs/team/TEAM-GUIDE.md`; danh mục việc làm được: `docs/team/CAPABILITIES.md`.

## Luật an toàn (agent phải giữ suốt quá trình)

1. **Không bao giờ hỏi, nhận, in hay đọc token/mật khẩu.** Token do `team_setup.py` tự ghi vào `.env`; kiểm bằng
   `python agentkit.py team_setup status` (chỉ báo set/missing). Không `cat .env`.
2. Không chạy daemon nền (`mr_watch`, `coordinator`, `group_watch`, `steward`, `supervise`, `orca_tabs`, timer hệ thống).
3. Không thêm khoá prod / kubeconfig / DB vào `.env`. Việc cần prod thì gửi group yêu cầu host (bước 7).
4. Không sửa code toolkit; chỉ chạy `team_setup` và lệnh kiểm.
5. Trên Windows dùng `python`, macOS/Linux dùng `python3`. Lệnh dưới viết `python`.

## Bước 1 — Kiểm công cụ

- `python --version` (cần ≥ 3.10) và `git --version`. Thiếu thì hướng dẫn người dùng cài, dừng ở đây.
- Claude Code đang chạy bằng **tài khoản của chính người dùng**. **[NGƯỜI LÀM]** Nhắc: không dùng chung tài khoản, không
  chép token đăng nhập của người khác.

## Bước 2 — Lấy code

- Hỏi người dùng muốn đặt toolkit ở thư mục nào (mặc định: `~/tools/Agent-Skill-Toolkit`).
- `git clone <URL_REPO_TOOLKIT> <thư mục>` rồi `cd <thư mục>` và `git checkout <TAG_STABLE>`.
- Không cần `pip install`: toolkit chỉ dùng thư viện chuẩn Python.

## Bước 3 — Tạo `.env` (agent tự làm)

- `python agentkit.py team_setup defaults` — tạo `.env` từ `.env.sample`, điền URL dùng chung của nhóm
  (`docs/team/defaults.json`) và cấu hình an toàn cho thành viên (`REVIEW_AUTO_POST=off`, `TOOLKIT_GUARD_ASK=on`,
  `MR_AUTOFIX=off`, `STEWARD_NOTIFY=off`).
- Kiểm `git check-ignore .env` phải in ra `.env`.

## Bước 4 — Lấy token: người dùng chỉ đăng nhập và bấm nút **[NGƯỜI LÀM]**

Script tự mở một cửa sổ trình duyệt **riêng** (không đụng trình duyệt hằng ngày), tự đọc token và ghi vào `.env`.
Agent **không** thấy token, chỉ thấy kết quả `ok` + tên tài khoản. Không bao giờ yêu cầu người dùng copy/dán token.

1. Nói trước với người dùng: "Một cửa sổ trình duyệt sẽ mở. Bạn đăng nhập GitLab, rồi bấm nút **Create personal
   access token** (tên và quyền đã điền sẵn). Không cần copy gì."
   Chạy: `python agentkit.py team_setup gitlab` (chờ tối đa 10 phút). Kết quả phải có `gitlab_user` đúng là họ —
   sai người ⇒ dừng, báo lại.
2. Nếu người dùng dùng aTask: "Cửa sổ sẽ mở aTask, bạn chỉ cần đăng nhập." Chạy: `python agentkit.py team_setup atask`
   (tạo PAT chỉ đọc bằng phiên đăng nhập của họ).
3. Azure DevOps (nếu cần) chưa tự động: hỏi chủ toolkit.
4. `python agentkit.py team_setup status` — mọi khoá cần dùng phải là `set`, `safe_settings_ok: true`.

Lỗi hết giờ ⇒ hỏi người dùng đã bấm nút / đăng nhập chưa rồi chạy lại lệnh đó.

## Bước 5 — Kiểm máy

- `python agentkit.py doctor` — tóm tắt cho người dùng: cái gì chạy được, cái gì thiếu.
- `python agentkit.py dev-automation:config` — kiểm `.env` đọc được (không in token).
- `python agentkit.py gitlab_api whoami` — phải ra đúng username GitLab của người dùng. Sai người ⇒ dừng, báo token
  không phải của họ.

## Bước 6 — Chạy thử

- `python agentkit.py capabilities list --group local` — giới thiệu cho người dùng những việc tự làm được.
- **[NGƯỜI LÀM]** Xin một link MR họ có quyền xem, rồi review thử theo lệnh `/review-mr <link>`. Vì
  `REVIEW_AUTO_POST=off`, kết quả chỉ là bản nháp — **không đăng gì lên GitLab**. Đưa bản nháp cho người dùng đọc,
  giải thích họ tự quyết đăng.
- Nếu họ dùng Azure/aTask: thử `/list-tasks` hoặc `/atask-search <từ khoá>` (chỉ đọc).

## Bước 7 — Gửi yêu cầu cho host

Giải thích cho người dùng:
- Việc cần quyền prod/k8s/Jenkins/môi trường: nhắn vào group FChat **<TÊN_GROUP_YÊU_CẦU_HOST>**.
- Lệnh có sẵn: `python agentkit.py capabilities list --group host` (vd `@bot env <repo>`, `review giúp MR <link>`,
  `@bot deploy <repo> lên dev | lý do: …`). Việc ghi chờ chủ host duyệt.
- **[NGƯỜI LÀM]** Nhắn chủ toolkit để được thêm vào group và danh sách người được gửi yêu cầu.

## Bước 8 — Dùng hằng ngày (nói với người dùng)

- Mở Claude Code **trong thư mục toolkit**, nói tự nhiên: "review MR <link>", "task của tôi", "ai gọi hàm X trong repo Y".
- Làm trong repo sản phẩm: đặt biến môi trường `CLAUDE_CODE_PLUGIN_DIRS=<thư mục toolkit>` rồi mở Claude Code trong
  repo đó.
- Cập nhật khi chủ toolkit báo tag mới: `git fetch --tags && git checkout <tag mới>`.
- Hướng dẫn: `docs/team/TEAM-GUIDE.md`; danh mục: `docs/team/CAPABILITIES.md` (đọc trên GitLab hoặc trong repo).
- Agent có thể sai: mọi nhận xét/thay đổi code người dùng đọc và chịu trách nhiệm trước khi đăng/merge.

## Kết thúc

Báo người dùng một bản tóm tắt: thư mục cài, tag, việc nào đã bật (theo token đã có), kết quả review thử, và cách
gửi yêu cầu cho host.
