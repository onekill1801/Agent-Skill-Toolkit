# Toolkit làm được gì — danh mục cho thành viên nhóm

> Sinh tự động từ `docs/team/capabilities.json` (cập nhật 2026-12-29) bằng `python agentkit.py capabilities render`. Đừng sửa tay file này. Hướng dẫn cài: `docs/team/TEAM-GUIDE.md`.

## Tự làm trên máy bạn

Chạy bằng tài khoản Claude và token của CHÍNH bạn, trong bản clone toolkit trên máy bạn. Bạn chỉ làm được những gì quyền của bạn cho phép.

### Review một MR

Agent checkout đúng diff của MR, đọc code liên quan, viết nhận xét có mức độ (blocker/major/minor). Bạn đọc rồi tự quyết đăng.

- Loại: chỉ đọc
- Cách dùng: `Trong Claude Code ở gốc toolkit: /review-mr <link MR>`
- Cách dùng: `hoặc nói: "review MR <link>"`
- Cần khoá `.env`: `GITLAB_URL`, `GITLAB_PRIVATE_TOKEN`

### Đọc / liệt kê task Azure DevOps

Xem task được giao, chi tiết một work item.

- Loại: chỉ đọc
- Cách dùng: `/list-tasks`
- Cách dùng: `/read-task <id>`
- Cần khoá `.env`: `AZURE_DEVOPS_ORG`, `AZURE_DEVOPS_PROJECT`, `AZURE_DEVOPS_PAT`

### Tra cứu aTask

Tìm task, thống kê theo trạng thái/ưu tiên/quá hạn, xem dự án/sprint.

- Loại: chỉ đọc
- Cách dùng: `/atask-search <từ khoá>`
- Cách dùng: `/atask-stats`
- Cách dùng: `/atask-projects`
- Cần khoá `.env`: `ATASK_BASE_URL`, `ATASK_PAT_TOKEN`

### Tạo / cập nhật task aTask

Tạo task, đổi trạng thái, thêm checklist — dưới tên bạn. Agent luôn hỏi xác nhận trước khi ghi.

- Loại: có ghi (hỏi xác nhận)
- Cách dùng: `/atask-create`
- Cách dùng: `nói: "tạo task … giao cho …"`
- Cần khoá `.env`: `ATASK_BASE_URL`, `ATASK_PAT_TOKEN`

### Sửa bug / làm tính năng từ task

Đọc task → tạo nhánh → code → test → MR dưới tên bạn. Hỏi xác nhận trước khi tạo nhánh/MR.

- Loại: có ghi (hỏi xác nhận)
- Cách dùng: `/fix-bug <id task>`
- Cách dùng: `/implement-feature <id task>`
- Cần khoá `.env`: `GITLAB_PRIVATE_TOKEN`, `AZURE_DEVOPS_PAT`

### Hiểu code: ai gọi, sửa thì ảnh hưởng gì

Nơi gọi một hàm, phạm vi ảnh hưởng khi sửa, test bị ảnh hưởng, lần theo stack trace.

- Loại: chỉ đọc
- Cách dùng: `python agentkit.py code_context callers <symbol> --repo <thư mục>`
- Cách dùng: `python agentkit.py code_context trace < stack.txt`

### Quét bảo mật repo

Endpoint không phân quyền, secret trong code/lịch sử git, cấu hình prod nguy hiểm; chỉ báo lỗi mới so với baseline.

- Loại: chỉ đọc
- Cách dùng: `python agentkit.py security_scan scan --repo <thư mục>`

### Tổng hợp thay đổi giữa các bản

Sinh CHANGELOG theo tag build/nhánh release của một repo.

- Loại: chỉ đọc
- Cách dùng: `python agentkit.py changelog generate --project <tên>`
- Cần khoá `.env`: `GITLAB_PRIVATE_TOKEN`

### Đọc FChat của bạn

Liệt kê hội thoại, đọc lịch sử, tìm người trong danh bạ — bằng phiên FChat của bạn.

- Loại: chỉ đọc
- Cách dùng: `/tchat`
- Cần khoá `.env`: `FCHAT_BASE_API_URL`, `FCHAT_BEARER_TOKEN`

### Kiểm máy + cấu hình

Báo OS, Python, CLI có/thiếu, khoá .env thiếu, tính năng nào chạy được.

- Loại: chỉ đọc
- Cách dùng: `python agentkit.py doctor`
- Cách dùng: `python agentkit.py capabilities list`

### Dựng chuẩn .agent/ cho repo sản phẩm

Sinh bộ kiến thức cho agent trong repo sản phẩm (kiến trúc, lệnh build/test, quy ước). apply = ghi file trong repo.

- Loại: có ghi (hỏi xác nhận)
- Cách dùng: `/agent-init`
- Cách dùng: `python agentkit.py agent_init scan --project <tên>`

### Dựng project mới từ yêu cầu

Làm rõ phạm vi, đề xuất kiến trúc, sinh khung code chạy được + commit đầu.

- Loại: có ghi (hỏi xác nhận)
- Cách dùng: `/new-product`

## Gửi yêu cầu cho host

Việc cần quyền/công cụ chỉ host có (prod, k8s, Jenkins, môi trường). Nhắn vào GROUP YÊU CẦU HOST trên FChat; host chạy bằng tài khoản chủ host, việc ghi luôn chờ chủ host duyệt, kết quả trả lại trong group.

### Nhờ host review MR — _có sẵn_

Host review MR và trả kết quả bằng thẻ R-n trong group (dùng khi bạn chưa cài toolkit hoặc hết quota).

- Loại: chỉ đọc
- Cách dùng: `review giúp MR <link GitLab>`
- Cách dùng: `review lại R-<số>  (sau khi đã sửa)`

### Môi trường đang chạy bản nào — _có sẵn_

Repo đang chạy phiên bản/commit nào ở dev/demo/sandbox/prod, kèm link tự kiểm.

- Loại: chỉ đọc
- Cách dùng: `@bot env`
- Cách dùng: `@bot env <repo>`

### MR đã lên môi trường nào — _có sẵn_

MR đã merge chưa, đã có ở môi trường nào.

- Loại: chỉ đọc
- Cách dùng: `@bot MR <số> <repo> ở đâu?`

### Yêu cầu deploy lên dev — _có sẵn (cần được cấp quyền)_

Tạo yêu cầu D-n; cần quyền deploy:dev, một người KHÁC có quyền approve:dev duyệt rồi host chạy Jenkins.

- Loại: có ghi (hỏi xác nhận)
- Cách dùng: `@bot deploy <repo> lên dev | lý do: …`
- Cách dùng: `duyệt D-<số> · từ chối D-<số>: <lý do> · huỷ D-<số>`

### Tạo task aTask qua group — _có sẵn_

Nháp thẻ T-n trong group, người tạo xác nhận thì host tạo task trên aTask.

- Loại: có ghi (hỏi xác nhận)
- Cách dùng: `@bot tạo task: <tiêu đề> | giao: @<người> | hạn: dd/mm/yyyy | mô tả: …`
- Cách dùng: `xác nhận T-<số> · xong T-<số>`

### Tôi có quyền gì / bot còn chạy không — _có sẵn_

Định danh và quyền của bạn trong group; bot còn sống không; danh sách lệnh.

- Loại: chỉ đọc
- Cách dùng: `@bot tôi là ai`
- Cách dùng: `@bot ping`
- Cách dùng: `@bot help`

### Hỏi tự do: log, pod, số đo prod — _đang TẮT — chủ host bật khi sẵn sàng (FCHAT_WATCH_FREEFORM)_

Câu hỏi tự nhiên ("log lỗi etask prod 30 phút qua", "pod nào restart", "lag Kafka topic X"). Host chạy agent CHỈ ĐỌC; việc ghi hiện nút duyệt cho chủ host.

- Loại: chỉ đọc
- Cách dùng: `@bot <câu hỏi>`

## Chưa mở cho thành viên

Tự động hoá riêng của chủ toolkit hoặc cần quyền nhạy cảm. Cần thì hỏi chủ toolkit.

### Steward / sổ việc / phát hiện prod

Sổ vấn đề các project, phát hiện bất thường prod theo giờ, agent tự sửa → MR Draft.

- Loại: có ghi (hỏi xác nhận)

### Review/autofix tự động chạy nền

mr_watch + coordinator tự review MR gắn tên chủ toolkit, vòng autofix. Chưa mở cho người khác vì agent tự ghi cần broker (xem kế hoạch nhóm).

- Loại: có ghi (hỏi xác nhận)

### Truy cập trực tiếp prod/DB/kubeconfig

DB prod, kubeconfig, port-forward, DBeaver — credential riêng của chủ toolkit. Thành viên dùng qua mục "Gửi yêu cầu cho host".

- Loại: chỉ đọc

### Ghi sổ deploy prod (KCR + Google Sheet)

Tạo record deploy prod; dùng service account của chủ toolkit.

- Loại: có ghi (hỏi xác nhận)
