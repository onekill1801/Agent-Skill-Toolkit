# Hợp đồng debate / review chéo (05/12/2026)

Dán khối dưới vào cuối mọi prompt phản biện gửi Codex/Fable. Lý do: 55/58 lượt Codex trong `temp/codex/` kết
thúc REVISE vì prompt chỉ giao "tìm lỗi", tiêu chí tuyệt đối, và chấm cả lộ trình một lúc.

```text
Phạm vi: CHỈ <bước/increment đang ship>. Rủi ro của bước sau: ghi vào "Rủi ro để sau", không chặn.
P1 chỉ khi: (a) do chính phần này gây ra, (b) rơi vào tiêu chí chặn đã chốt, (c) không phải giới hạn đã thừa
nhận rõ kèm đường xử lý. P1 có sẵn ở HEAD trước phần này ⇒ "có sẵn", không chặn.
Câu hỏi chốt cho mỗi phát hiện: "Có chặn việc ship phần này không? Nếu không: điều kiện nghiệm thu hay rủi ro?"
Phán quyết 1 dòng cuối: VERDICT: ACCEPT | ACCEPT-WITH-CONDITIONS (liệt kê điều kiện đo được) | REVISE.
```

Luật dừng (24/11): quá 3 vòng REVISE ⇒ dừng, phân loại (do phần này / có sẵn / ca hiếm / do bản sửa trước), tìm
lỗi thiết kế, báo người dùng.
