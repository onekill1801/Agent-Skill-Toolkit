# MR autofix loop — review → fix → review again, until clean (max 3 rounds)

Status: v4.1 (03/12/2026; + 4 điểm Codex r4) — ĐƠN GIẢN HOÁ sau 3 vòng Codex REVISE (temp/codex/mr-autofix/r{1,2,3}-out.md).
v1–v3 cố làm chuỗi intent → action → reconcile chạy đúng một lần qua store/job/GitLab/FChat; mỗi bản vá
mở khe mới (r3: 2/4 điểm do chính bản vá r2). v4: controller **nhìn trạng thái thật mỗi chu kỳ rồi làm
một bước idempotent**; chỉ push có bảo vệ cứng.

## 1. Quyết định người dùng (03/12 — cố định)

| | |
|---|---|
| Kích hoạt | CHỈ khi **tôi** nhắn FChat yêu cầu review một MR **do tôi tạo**. Còn lại: chỉ review như cũ |
| Đạt | review ĐÃ ĐĂNG không còn finding blocker/major mở (mới + carried not_fixed/disputed) |
| Agent sửa | blocker + major + minor (bỏ nit) |
| Kiểm trước push | build + test liên quan (CodeGraph). CodeGraph không chạy được → DỪNG + báo |
| Trần | 3 vòng sửa |
| Báo | FChat nhóm group_watch; lịch sử trên MR |
| Ưu tiên | đơn giản, có sớm. Cấm tuyệt đối: push sai, mất code, lặp vô hạn. Trùng comment/tin hiếm: chấp nhận |
| Tin cậy | agent sửa = mức agent `implement` hiện có (không token GitLab, không push); sandbox OS để sau |
| Không làm | tự merge; sửa MR người khác; force ghi đè |

## 2. Tiêu chí chặn khi debate (chốt trước)

Chỉ chặn: blocker/major **do phần này gây ra** dẫn tới **push sai** (sai nhánh, sai commit, commit chưa
kiểm, ghi đè commit người), **mất code**, hoặc **lặp vô hạn / tiêu quota không giới hạn**. Mọi thứ khác
(trùng comment/tin, trễ, edge hiếm cần người) → danh sách làm sau (§9).

## 3. Thành phần

- **Ledger** `work/reviews/<pid>/autofix/<iid>.json` (ghi tmp + `os.replace`, dưới `rc.file_lock`):
  `{loop_id, status: running|passed|stopped|needs_human|cancelled, started_at, request_at,
  rounds_used, waiting_head, reason, rounds: [{n, reviewed_head, task_ref, pushed_sha, result}]}`.
  Ledger chỉ là bộ nhớ; sự thật = GitLab (head, notes) + `posted_rounds` của job review.
- **`autofix.tick()`** — chạy mỗi chu kỳ Coordinator, KHÔNG gọi agent, rẻ. Một máy duy nhất có
  `MR_AUTOFIX=on` (máy đang chạy review); máy khác `off` (mặc định) → tick không làm gì.
- **Task `mr_autofix`** — một vòng sửa (§5), đăng ký trong `coordinator.load_registry`, store
  `resource = "mr:<pid>-<iid>"` (một vòng/MR tại một thời điểm trên máy này).
- Nguồn `autofix` thêm vào `gate.SOURCES` (kinds review_mr) và `REVIEW_AUTO_POST_SOURCES` mặc định
  (các luật tự đăng khác giữ nguyên).

## 4. tick() — mỗi MR có ledger `running`, hoặc job review có request FChat mới của tôi

Bắt đầu / mở lại: job review có request `{source: fchat, by_id: <FChat id của tôi>}` với `at` >
`request_at` của ledger (hoặc chưa có ledger) VÀ tác giả MR = user GitLab của token:
- chưa có ledger, hoặc ledger đã đóng → ledger mới `{loop_id, running, request_at=at, rounds_used=0,
  waiting_head=<head sống>}`.
- ledger `running` → cập nhật `request_at`, giữ nguyên vòng.

Với ledger `running`, đọc MR sống (state, head H, author, draft):
1. MR đóng/merge → `cancelled`.
2. Đang có task `mr_autofix` mở cho MR (store, theo ref) → chờ.
3. H ≠ `waiting_head` (người push, hoặc bot vừa push — ledger đã ghi `waiting_head = pushed_sha` TRƯỚC
   khi push, §5.7) → `waiting_head = H`. (Vòng đã dùng không hoàn lại.)
4. Có review ĐÃ ĐĂNG ở đúng H (entry `posted_rounds` head == H — bất kể đăng trước hay sau request:
   cùng code → cùng review; review_queue cũng chặn review lại cùng head). Entry `archive_failed` hoặc
   `review_file_sha` không khớp file → `needs_human`. Vòng trước bắt đầu từ chính H mà head chưa đổi
   (task kết thúc không push) → `needs_human` (không sửa lại cùng input):
   - hết blocker/major → `passed`. Nếu `rounds_used` ≥ 1: comment ✅ + FChat ✅.
   - còn, `rounds_used` < 3 → `rounds_used += 1`, ghi ledger, RỒI `store.add(mr_autofix,
     ref=autofix:<pid>-<iid>:<loop_id>:<n>, data={reviewed_head: H, review entry})`. Crash giữa hai bước:
     chu kỳ sau thấy round n trong ledger mà không có task ref đó (tìm cả task đã đóng) → add lại.
   - còn, `rounds_used` == 3 → `stopped`: comment ⛔ (finding còn mở) + FChat ⛔.
5. Chưa có review đã đăng ở H → `review_flow.enqueue(source=autofix)` (idempotent: add_job gộp).
   Đếm bền `review_requests[H]` trong ledger: tối đa 2 lần / head / loop; lần thứ 3 → `needs_human`
   (review lỗi liên tục không được xin lại vô hạn). Job review đang `queued/running` cho MR → chờ, không
   đếm. Hai lần xin cách nhau ≥ 10 phút (`MR_AUTOFIX_REVIEW_RETRY_SEC`). Codex r5: thiết kế chốt; điểm
   còn lại (diff của bộ chọn) là yêu cầu hiện thực ở §5.5.

Vì bước 4 chỉ tiến khi có review đã đăng ở head SỐNG và `rounds_used` tăng trước khi tạo task, không có
đường nào sinh vòng thứ 4 hay sửa lặp trên cùng một head.

## 5. Task `mr_autofix` (engine checkpoint; một vòng)

1. **inputs** — từ entry `posted_rounds` ở `reviewed_head`: review.json + prev.json archive →
   danh sách finding mới (blocker/major/minor) + carried not_fixed/disputed (id, severity, file, line,
   title, body). Thiếu file / history_gap → `needs_human`.
2. **check** — MR mở, không Draft, author = tôi, source project == target project, nhánh nguồn không
   phải nhánh mặc định / protected (GitLab API) / develop|prod|uat|main|master|release/*|merge/*,
   head sống == `reviewed_head`. Sai → vòng kết thúc (`needs_human` cho lỗi nhánh; head đổi → chỉ kết
   thúc task, tick xử lý head mới).
3. **prepare** — clone dùng một lần `temp/autofix/<pid>-<iid>-<loop>-<n>`: `git init` + `fetch --depth 1`
   đúng `reviewed_head` (ghim tạm `refs/autofix/<loop>-<n>` ở repo nguồn) từ clone/cache của review
   (`review_ws.open_repo`); remote = đường dẫn local, không token. Clone đủ lịch sử etask qua upload-pack
   mất > 10 phút (đo 05/12) nên chỉ lấy một commit. Checkout → nhánh `autofix`.
   Resume: xoá clone, làm lại từ `reviewed_head` (vòng đã tính).
4. **fix** — agent role `implement`, cwd = clone, env `agent_env()` + `GIT_CONFIG_GLOBAL=<file rỗng>`,
   `GIT_CONFIG_NOSYSTEM=1`, `GIT_TERMINAL_PROMPT=0`; deny Read/Edit `~/.ssh`, `~/.git-credentials`,
   `<toolkit>/.env`, `work/secrets`. Prompt: danh sách finding (DATA) + luật: chỉ sửa file trong clone,
   không commit/push, ghi `autofix_report.json` {id: fixed|not_fixed|disputed + lý do}. Report thiếu id /
   không đổi file nào → `needs_human`. Controller commit `fix(review r<n>): …`.
5. **verify** — lệnh build/test từ cấu hình TIN CẬY ngoài repo (`work/projects.json` → `autofix`
   của project; mặc định theo stack: maven `mvn -o -q -DskipTests compile test-compile`,
   `mvn -o -q test -Dtest=<list> -DfailIfNoTests=false -Djacoco.skip=true`). Test liên quan = CodeGraph
   (`cg.build_graph` + `cg.select_tests`). Hai bẫy đã đo 05/12 trên etask: (a) `codegraph affected` 0.9.8
   chỉ đi theo import → 0 test cho file có test cùng package; (b) `codegraph sync` XOÁ cạnh đi vào mọi file nó
   index lại (BackgroundJobServiceImplTest → Impl: 7 cạnh → 0) → index seed+sync âm thầm mất test. Nên: mỗi
   loop dựng MỘT đồ thị đầy đủ (`codegraph init` trên clone sạch ở reviewed_head của vòng 1, kiểm đủ mọi file
   code + sha256, chép ra `temp/autofix/graphs/<pid>-<iid>-<loop>.db`, KHÔNG bao giờ sync). Mỗi vòng coi mọi
   thay đổi G..S là "đổi" (G = commit của đồ thị) → tập test bao trùm, file bị xoá vẫn còn node để tìm phụ
   thuộc. Đọc thẳng cạnh calls/references/instantiates/imports, tối đa 2 bước qua file production, trần 300
   test = lỗi. Giá: init etask ~28 phút, 1,5 GB RAM, một lần mỗi loop. Mỗi test chọn phải là class JVM
   (FQCN dưới src/test/<lang>/), và báo cáo JUnit phải cho thấy class đó chạy ≥1 test (tests − skipped);
   không thì `needs_human`. Guard xét TỪNG commit reviewed_head..S. Bộ chọn phải trả LỖI tách khỏi
   "rỗng": exit code ≠ 0 (của CodeGraph VÀ của `git diff` lấy file đổi — `cg._hunks` hiện bỏ qua exit
   code), timeout, JSON hỏng, index không `ready`, danh sách bị cắt (cap 50 của `affected_tests`), tập
   file bộ chọn thấy ≠ `git diff --name-only reviewed_head S` (tự tính, kiểm exit code) → lỗi → `needs_human` (không push). Chỉ "chạy thành công + 0 test" mới là
   "0 test được chọn" → chỉ build, comment ghi rõ. Cây làm việc: `git clean -xfd` + `git status
   --porcelain --ignored` rỗng TRƯỚC verify (verify = checkout sạch của S, không file ignore/untracked
   nào ảnh hưởng build), và `git status --porcelain` rỗng SAU verify; HEAD == S cả hai lúc. Đỏ → agent sửa tiếp (tối đa 2 lượt, cùng luật),
   commit, verify lại từ đầu. Vẫn đỏ → `needs_human`.
6. **guard** — trên SHA cuối S: `merge-base --is-ancestor reviewed_head S`; mọi commit
   `reviewed_head..S` không merge commit, không symlink/submodule, không file > 1 MB, không chạm path
   protected (`ladder.protected_changes`: test/CI/build/spec). Vi phạm → `needs_human`. S phải là SHA
   vừa verify.
7. **push** — ghi ledger `rounds[n].pushed_sha = S` và `waiting_head = S`; kiểm lại check (bước 2) ngay
   trước; từ clone chính: `git fetch <clone> S` rồi
   `git push --force-with-lease=refs/heads/<src>:<reviewed_head> origin S:refs/heads/<src>`
   (CAS giá trị hiện tại phía server; S là con cháu của reviewed_head → không phải force thật). Từ chối
   → vòng kết thúc (head người push sẽ được tick xử lý). Lỗi mạng / mơ hồ → `ls-remote`: == S → coi như
   đã push; còn lại → `needs_human` (không tự push lại). ABA thật (H→X→H) không phát hiện — chấp nhận.
8. **comment** — note "🔧 Vòng n" có marker `<!-- ai-autofix:<iid>:<loop_id>:<n> -->` (tìm marker
   trước khi đăng): bảng finding → fixed/not_fixed/disputed + lý do, link commit, verify (lệnh, số
   test, SHA).
9. **enqueue** — `review_flow.enqueue(source=autofix)` cho S. Bỏ sót cũng không sao: tick bước 5 xin lại.

`needs_human` ở bất kỳ bước: ledger `needs_human` + reason, comment ⚠️ + FChat ⚠️.

## 6. FChat

Một nơi báo: nhóm `FCHAT_WATCH_GROUP` (`MR_AUTOFIX_NOTIFY` để đổi), qua bot bảng việc nếu nhóm có.
- Review lần đầu (do tôi yêu cầu) → thông báo review thường như hiện nay.
- Review do vòng xin (source autofix) → `review_post._requesters` chỉ chọn request fchat → không báo.
- Kết thúc vòng (chỉ khi `rounds_used` ≥ 1, hoặc needs_human/stopped): ✅ / ⛔ / ⚠️ — một tin; ghi
  `notified` vào ledger sau khi gửi (crash giữa chừng → có thể gửi 2 lần: chấp nhận).

## 7. An toàn (tóm tắt)

Push sai bị chặn bởi: chỉ MR tôi + tôi yêu cầu; nhánh không dài hạn/protected/fork; CAS theo
reviewed_head; S == SHA đã verify + guard; một máy. Mất code: không force, không reset nhánh remote,
clone riêng. Lặp vô hạn: `rounds_used` tăng trước khi tạo task, chỉ tiến khi review đã đăng ở head
sống, trần 3; enqueue throttle. Rủi ro còn lại đã chấp nhận: agent đọc được file máy qua Bash (§1).

## 8. Tăng dần

1. ledger + tick (chỉ đọc + log, `MR_AUTOFIX=shadow` không add task) + test đơn vị.
2. task mr_autofix tới verify + guard, **không push** (shadow): chạy thật trên 1 MR của tôi.
3. push + comment + enqueue + FChat (`on`); thử 1 MR thật tới hết vòng. Hiện thực 07/12: push từ repo chính (fetch nhánh `autofix` của clone, không dùng config/hook của clone), tới URL project bằng token toolkit, `--no-verify`; tiền tố commit theo `work/projects.json` `autofix.commit_prefix`; FChat theo nhóm của yêu cầu FChat mới nhất của tôi.

## 9. Làm sau

Đa máy (lease chung); sandbox OS; chống trùng comment/tin tuyệt đối; vòng cho MR không do tôi yêu
cầu; ngoại lệ sửa test.

## 10. Kích hoạt bằng nhãn + ghim máy (08/12)

Người dùng chốt 08/12: MR của chương trình etask ×100 (và MR khác của tôi) vào vòng autofix **không cần nhắn
FChat**; autofix **chỉ chạy ở ubuntu-c**.

- **Nhãn** `MR_AUTOFIX_LABEL` (mặc định `autofix`, `off` = chỉ FChat). Vòng mở khi MR **của tôi**, đang mở, có
  nhãn; thời điểm yêu cầu = lần `add` nhãn mới nhất (`resource_label_events`). Gỡ nhãn rồi gắn lại ⇒ vòng mới
  sau khi vòng cũ đã đóng (cùng luật `request_at` mới hơn như FChat). Vẫn áp `MR_AUTOFIX_SINCE`.
  Hỏi GitLab tối đa mỗi `MR_AUTOFIX_LABEL_POLL_SEC` (300 s, cache `temp/autofix/label_requests.json`); GitLab
  lỗi ⇒ giữ kết quả cũ. MR có nhãn mà chưa có job review ⇒ `review_flow.enqueue(source=autofix)` (chỉ ở `on`).
  Vòng mở bằng nhãn không có đích FChat ⇒ chỉ ghi chú trên MR.
- **Ghim máy** `MR_AUTOFIX_MACHINE` (alias trong ô runner, vd `ubuntu-c`). `.env` được đồng bộ giữa các máy nên
  cờ `MR_AUTOFIX=on` không còn đủ để chọn máy: máy khác alias ⇒ `tick` không làm gì. Máy được ghim vẫn nhận
  `mr_autofix` + `review_mr@autofix` khi runner đang chọn máy khác (`runner.apply_hold(extra_kinds=…)`).
  Hold dạng `kind@source` (store.claim): chỉ task `review_mr` có `intake.source = autofix` — review thường còn
  tồn trong store máy này (vd chặn chờ duyệt) KHÔNG chạy khi máy khác là runner. Store là cục bộ từng máy:
  task `mr_autofix` chỉ sinh ở máy có `tick` chạy = máy được ghim.
- Đọc GitLab: đủ mọi trang (100/trang, tối đa 20 trang) cho cả danh sách MR lẫn `resource_label_events`; lỗi HTTP
  /mạng ⇒ giữ kết quả cũ và chờ hết chu kỳ poll.
- Gắn nhãn: `gitlab_api.py update-mr <iid> --add-labels autofix` ([WRITE]).
- Giới hạn: cặp MR develop/prod được sửa độc lập (mỗi MR một vòng) — có thể lệch nhau; người xem lại khi merge.
