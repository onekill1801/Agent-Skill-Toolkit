---
name: be-delusional
description: >
  Đẩy mục tiêu của một việc lên 10x–100x (hoặc cắt mạnh / hệ thống hoá toàn bộ / chứng minh hoặc phản ví dụ),
  khoá bằng bất biến cứng + cách chứng minh + mức sàn trung thực, rồi VIẾT LẠI prompt và DỪNG chờ duyệt.
  Không sửa code. Trigger: "/be-delusional", "be delusional", "10x this", "100x this", "đẩy mục tiêu",
  "làm tham vọng hơn", "bản tham vọng". KHÔNG dùng cho: hotfix / sự cố prod / sửa máy móc / thêm tính năng.
disable-model-invocation: true
---

# Be delusional

Nguồn: DannyMac180/skills `be-delusional` (MIT), theo ý của Lauren Tan (@poteto): "your prompts should feel a
little delusional". Bản này chỉnh cho toolkit: guardrail của toolkit luôn là bất biến, số đo nền lấy từ nguồn thật,
kết quả đẩy vào luồng có sẵn.

Mục tiêu nhỏ cho kết quả nhỏ. Mục tiêu gấp 10–100 lần buộc đo, thiết kế lại, xoá cả lớp — miễn là nó bị khoá
bởi một bất biến không được phá và một cách chứng minh thật.

## Đầu vào

Việc = phần sau `/be-delusional`; trống thì lấy yêu cầu gần nhất trong hội thoại; không có thì hỏi một dòng rồi dừng.
Làm trong repo sản phẩm (`work/projects.json`): đọc nhanh code liên quan, `work/memory/` của project đó, MR đang
mở, số đo đã có — trước khi đặt mục tiêu. Chỉ ĐỌC. Không deploy, không bật cờ, không chạy lệnh ghi.

## Luật

- **Cùng một trục, nhân lên** (tốc độ, độ đơn giản, độ phủ, độ tin cậy, chi phí, độ chặt). Không thêm tính năng, không việc phụ.
- **Mục tiêu cực đoan + bất biến cứng.** Thiếu bất biến = phá hoại; có bất biến = lực ép.
- **Cụ thể, kiểm được.** Cấm "world-class", "cải thiện mạnh". Dùng số (`10x`, `p95 < X ms`, `xoá 50%`, `0 còn lại`),
  lượng từ (`mọi`, `tất cả`) hoặc tiêu chí hình thức.
- **Số liệu có nguồn.** Mỗi con số nền ghi nguồn (Kibana, `[SQLSTAT]`, log job, memory file + ngày). Không có nguồn ⇒
  ghi `[chưa đo]` và đưa bước đo vào prompt, không bịa.

### Bất biến luôn có (guardrail toolkit — thêm vào MỌI prompt viết lại)

- Không ghi lên prod / không deploy prod / không chạy DDL prod khi chưa hỏi người dùng.
- Tạo MR rồi DỪNG — không tự merge vào develop / prod / uat.
- Vitess / Liquibase / routing rule: có backup + kế hoạch quay lui trước khi đổi; bảng mới tránh từ khoá vtgate.
- Mọi `[WRITE]` / `notifier.py` theo CLAUDE.md Guardrail.

## Các bước (trả lời ngắn, cụ thể, trước khi viết lại)

1. **Trần đang đặt thấp.** Yêu cầu hiện tại ngầm chấp nhận cải thiện nhỏ nào, và sẽ dẫn tới chỉnh vặt cục bộ nào?
2. **Đòn bẩy bậc độ lớn.** Chọn 1 kiểu (hoặc 2 nếu bổ trợ nhau) và nêu mục tiêu mới:
   - **10x–100x** một chỉ số (latency, throughput, bộ nhớ, chi phí, thời gian build/test, token).
   - **Cắt mạnh**: xoá ≥50% code / config / dependency / bước quy trình mà giữ mọi hành vi cần có.
   - **Hệ thống hoá toàn bộ**: quét cả lịch sử / bề mặt (mọi lỗi đã fix, mọi endpoint, mọi cờ, mọi bẫy trong memory)
     thành check tự động vĩnh viễn.
   - **Chứng minh hoặc phản ví dụ**: rút bất biến ngầm, kiểm hình thức / fuzz / đối soát, hoặc chỉ ra phản ví dụ cụ thể.
3. **Bất biến cứng** riêng của việc (cộng guardrail toolkit ở trên).
4. **Cách chứng minh + mức sàn trung thực.** Phép đo / test / diff stat nào chứng minh thành công; nếu chạm trần thật
   (vật lý, thuật toán, kiến trúc) thì bằng chứng nào cho thấy trần đó để dừng với kết quả thật thay vì giả.

## Viết lại

Một khối code fenced, giọng người dùng, chạy được ngay, gồm: mục tiêu bậc độ lớn · số đo nền + nguồn · bất biến
(riêng + guardrail toolkit) · cách chứng minh + yêu cầu chứng minh trần thật nếu không đạt.

Ghi bản viết lại vào `temp/delusional/<project>-<slug>.md`. Dừng. Đề xuất 1 dòng chạy tiếp bằng một trong:
`/auto-dev <prompt>` (checkpoint mode) · `proposals.py new --repo DIR --question "<prompt>"` (debate → ADR).
Không tự chạy khi người dùng chưa đồng ý.
