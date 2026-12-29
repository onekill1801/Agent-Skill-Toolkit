# Hướng dẫn cho thành viên nhóm

Toolkit này là một bộ skill cho Claude Code giúp làm việc hằng ngày: review MR, đọc task, hiểu code, quét bảo mật…
Mỗi người chạy toolkit **trên máy mình, bằng tài khoản Claude và token của chính mình**. Việc bạn không tự làm được
(cần quyền prod, k8s, Jenkins…) thì **nhắn vào group yêu cầu host** trên FChat, host làm giúp.

- Danh mục đầy đủ việc làm được: [`CAPABILITIES.md`](CAPABILITIES.md) hoặc mở `capabilities.html` bằng trình duyệt
  (có ô tìm và lọc theo nhóm). Trong terminal: `python agentkit.py capabilities list`.
- Có thắc mắc hoặc lỗi: nhắn chủ toolkit.

## 1. Hai cách dùng

| | Tự làm trên máy bạn | Gửi yêu cầu cho host |
|---|---|---|
| Chạy bằng | tài khoản Claude + token của bạn | tài khoản của chủ host |
| Làm được | những gì quyền của bạn cho phép | việc cần quyền host: môi trường, deploy dev, review hộ… |
| Ghi ra ngoài | dưới tên bạn, agent hỏi bạn trước | chủ host duyệt trước khi chạy |
| Cách dùng | Claude Code trong thư mục toolkit | nhắn vào group FChat "<TÊN GROUP YÊU CẦU HOST>" |

## 2. Cài trên máy bạn (khoảng 20–30 phút)

1. **Yêu cầu:** Python 3.10+, Git, [Claude Code](https://claude.com/claude-code) đăng nhập bằng **tài khoản của bạn**
   (không dùng chung, không chép token của người khác). Windows dùng `python`, macOS/Linux dùng `python3`.
2. **Lấy code:** `git clone <URL repo toolkit>` rồi `git checkout <tag stable mới nhất>` (chủ toolkit báo tag).
   Toolkit chỉ dùng thư viện chuẩn Python, không cần `pip install`.
3. **Cấu hình:** chép `.env.sample` thành `.env` ở gốc repo, chỉ điền các khoá cho việc bạn dùng:

   | Việc | Khoá |
   |---|---|
   | Review MR, MR, nhánh | `GITLAB_URL`, `GITLAB_PRIVATE_TOKEN` (token của bạn) |
   | Task Azure DevOps | `AZURE_DEVOPS_ORG`, `AZURE_DEVOPS_PROJECT`, `AZURE_DEVOPS_PAT` |
   | aTask | `ATASK_BASE_URL`, `ATASK_PAT_TOKEN` |
   | Đọc FChat của bạn | `FCHAT_BASE_API_URL`, `FCHAT_BEARER_TOKEN` |

   Token GitLab: nếu chỉ review thì tạo token **chỉ đọc** (`read_api`, `read_repository`) cho an toàn.
   **Không** điền khoá prod/kube/DB — những việc đó gửi host.
4. **Kiểm máy:** `python agentkit.py doctor` — báo thiếu gì.
5. **Cấu hình an toàn cho thành viên** (thêm vào `.env`, đừng đổi):
   - `REVIEW_AUTO_POST=off` — review chỉ ra bản nháp, bạn tự quyết đăng (mặc định của code là `shadow`, nên phải đặt).
   - `TOOLKIT_GUARD_ASK` để trống hoặc `on` — agent hỏi trước mọi lệnh ghi/gửi tin.
   - **Không** chạy các daemon nền (`mr_watch`, `coordinator`, `group_watch`, `steward`…) — đó là phần của host.

## 3. Dùng hằng ngày

Mở Claude Code **trong thư mục toolkit**, rồi nói tự nhiên hoặc gõ lệnh có sẵn:

- `review MR <link>` hoặc `/review-mr <link>` — đọc bản nhận xét, sửa/bỏ ý không đúng, rồi tự đăng.
- `/list-tasks`, `/read-task <id>` — task Azure DevOps của bạn.
- `/atask-search <từ khoá>`, `/atask-stats` — tra aTask.
- `/fix-bug <id>`, `/implement-feature <id>` — agent tạo nhánh + MR dưới tên bạn (hỏi bạn trước khi tạo).

Làm trong repo sản phẩm thay vì thư mục toolkit: đặt biến môi trường `CLAUDE_CODE_PLUGIN_DIRS=<thư mục toolkit>` rồi
mở Claude Code trong repo đó — toolkit được nạp như plugin.

Nguyên tắc khi đọc kết quả của agent: **agent có thể sai**. Mọi nhận xét review, mọi thay đổi code, bạn đọc và chịu
trách nhiệm trước khi đăng/merge.

## 4. Gửi yêu cầu cho host

Nhắn vào group **"<TÊN GROUP YÊU CẦU HOST>"** (chỉ người trong danh sách được phép mới được xử lý). Lệnh hiện có:

| Muốn | Nhắn |
|---|---|
| Nhờ review MR | `review giúp MR <link GitLab>` → thẻ R-n; sửa xong: `review lại R-<số>` |
| Repo đang chạy bản nào ở các môi trường | `@bot env` · `@bot env <repo>` |
| MR đã lên môi trường nào | `@bot MR <số> <repo> ở đâu?` |
| Deploy lên dev | `@bot deploy <repo> lên dev \| lý do: …` → D-n, một người KHÁC có quyền duyệt `duyệt D-<số>` |
| Tạo task aTask | `@bot tạo task: <tiêu đề> \| giao: @<người> \| hạn: dd/mm/yyyy \| mô tả: …` rồi `xác nhận T-<số>` |
| Quyền của tôi / bot còn chạy không | `@bot tôi là ai` · `@bot ping` · `@bot help` |

Hỏi tự do (xem log, pod, số đo prod) **đang tắt**; khi chủ host bật sẽ báo trong group.

Lưu ý:
- Host chạy bằng tài khoản chủ host ⇒ mọi việc **ghi** (deploy, tạo task, đăng comment) đều chờ chủ host duyệt; có
  thể mất thời gian nếu chủ host bận.
- **Không** gửi mật khẩu, token, dữ liệu khách hàng vào group.
- Mỗi yêu cầu được ghi lại người yêu cầu.

## 5. Cập nhật

Chủ toolkit báo tag mới trong group. Cập nhật: `git fetch --tags` rồi `git checkout <tag mới>`. Không chạy nhánh
đang phát triển của chủ toolkit.

## 6. Dữ liệu và chính sách

- Khi dùng toolkit, code và nội dung task/MR bạn đưa cho agent sẽ được gửi tới nhà cung cấp mô hình (Anthropic).
  Chỉ dùng với dữ liệu mà chính sách công ty cho phép. [Cần chủ toolkit xác nhận chính sách trước khi mời thành viên.]
- Toolkit không mang theo kiến thức/ghi chú riêng của chủ toolkit (thư mục `work/` không nằm trong git).
- Rời nhóm: thu hồi token GitLab/aTask/Azure của bạn, xoá `.env`, báo chủ toolkit gỡ bạn khỏi danh sách group yêu cầu.
