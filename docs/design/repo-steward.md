# Repo steward — vòng tự động: theo dõi → sửa → MR → review → merge → deploy → kiểm → theo dõi

Trạng thái: **r2 (05/12/2026)** — vòng 1 Codex/Fable REVISE; vòng 2 Codex REVISE (khe đổi máy, cây merge, ranh giới
quyền trước S2), Fable REVISE (O-1 root sau deploy, N-1 kiểm lại không trần): `temp/codex/repo-steward/*-r{1,2}.md`.
Thay đổi ở §12.
**Vòng 3:** Fable ACCEPT; Codex REVISE (3 điểm). Theo luật 24/11 (quá 3 vòng REVISE): DỪNG, phân loại ở §13, chờ
người dùng trước khi sửa tiếp. Áp cho mọi project trong registry;
project đầu tiên: **etask**.

## 1. Mục tiêu

Người dùng là người quản lý chính repo (nhiều người cùng commit: từ 20/11 trên `develop` có truongnx48 337,
người dùng 237, nguyendangnamphong 51, 5 người khác 63 commit). Ba trách nhiệm: **tốc độ**, **chính xác**,
**phát triển/nâng cấp** app — chạy thành quy trình tự động; người dùng chỉ vào khi thật sự cần.

| Chỉ số (ghi từ S0) | Ý nghĩa |
|---|---|
| H — phút người dùng/ngày | phải giảm dần (đo bằng số mục hộp quyết định + thao tác tay ghi vào sổ) |
| MTTD / MTTR | lỗi xuất hiện → item tạo / → bản sửa `verified@env` |
| Lỗi lọt | lỗi do MR đã qua vòng bị phát hiện ở env sau |
| Vòng / MR; % MR merge không cần người sửa | chất lượng vòng ①↔② |

## 2. Quyết định của người dùng (cố định)

| Ngày | Quyết định |
|---|---|
| 05/12 | Luồng 4 nhóm: (1) phát triển, (2) review 2 mức, (3) test 3 loại, (4) theo dõi vận hành; lỗi ở 2/3/4 đá về 1 |
| 05/12 | **Merge khi đủ điều kiện** (thay luật 23/11). Điều kiện = §6 |
| 05/12 | **Rollback prod: agent không có quyền** — chỉ phát hiện + báo ngay kèm bằng chứng + bản đề xuất quay về |
| 05/12 | Chạy được trên **bất kỳ máy nào người dùng bật** |
| 05/12 | Sổ lưu **SQLite**, chia sẻ bằng **chép khi đổi máy**; mỗi lúc một máy ghi |
| 12/11, 25/11 | Tự làm việc thường non-prod (nhánh, push, MR kể cả target `prod`, build Jenkins dev). Hỏi: xoá, prod (merge vào prod, deploy/restart prod, ghi DB/API prod, đổi config prod), báo người khác |
| 24/11 | Quá 3 vòng REVISE → dừng, phân loại, xem lại thiết kế, báo người dùng |
| 26/11 | Việc app tự làm được lúc deploy thì để app làm |
| 03/12 | Autofix chỉ kích hoạt khi người dùng nhắn FChat về MR của mình — **steward cần mở rộng (Q2)** |
| 05/12 | **Merge một chạm trước** (giữ phương thức merge hiện tại; steward làm tới bước merge, người bấm [Merge] trên màn quản lý); đo 2 tuần tần suất `develop` đổi rồi xét semi-linear (Q4) |
| 05/12 | **Dùng token GitLab của người dùng** trước; khoá cấu hình riêng `STEWARD_GITLAB_TOKEN` (thiếu ⇒ dùng `GITLAB_PRIVATE_TOKEN`) để sau này đổi sang bot chỉ cần đổi token (Q1) |
| 05/12 | **Worker chạy full quyền trước** (chưa user OS riêng — Q5). Bù bằng chặn phía client trong code steward (chỉ target `develop`, không gọi đường prod, nhật ký); đây KHÔNG phải ranh giới — rủi ro người dùng chấp nhận Hệ quả đã ghi nhận (Codex S0 r2): mọi tiến trình dưới user OS của người dùng giả được quyết định "người" trên sổ (`human.web_decision`, giả TTY, hoặc ghi thẳng `ledger.db`) — kiểm trong tiến trình chỉ chặn agent của toolkit và nhầm lẫn |
| 05/12 | Chấp nhận mặc định: autofix trên MR steward tạo (trong ngân sách gốc); MR đồng nghiệp chỉ review + đăng; không tự merge `prod`; im lặng ≠ duyệt |
| 05/12 | Cần **màn quản lý tương tác** (dashboard hiện có): tổng quan env, hộp quyết định, bảng việc, chi tiết item, tính năng, theo dõi. Toolkit = ứng dụng truyền thống (sổ, trạng thái, luật, cổng, giao diện) + LLM (đề xuất, code, review) |

## 3. Luồng

```
 nguồn: người dùng / aTask ─┐
 ③ test env đỏ ─────────────┤
 ④ phát hiện (đã xác minh) ─┼─► ⓪ SỔ (gộp trùng · đề xuất cùng gốc · độ nặng × env · ngân sách theo gốc)
 MR của đồng nghiệp ────────┼──────────────────────────────────────────┐ (chỉ review + đăng)
                            ▼                                          │
 ① PHÁT TRIỂN  làm rõ → plan → debate (theo làn) → code + unit (so base)
                            ▼                                          │
 ② REVIEW      mức 1 diff · mức 2 so code gốc · review chéo model khác ─► đăng GitLab ◄┘
                 ├ chưa đạt → ① (≤ 3 vòng/MR; ngân sách gốc §4.0)
                 ▼ đạt
 ⓜ MERGE       §6 trên cây tích hợp H+B (đạt hết → tự merge develop; thiếu → hộp quyết định)
                            ▼
 ⓓ DEPLOY      dev: tự · sandbox: hỏi · prod: yêu cầu deploy sau khi người xác nhận
                            ▼  (deploy xong = rollout hoàn tất, image digest ↔ commit)
 ③ TEST ENV    product_failure → ⓪ · không kết luận → đo lại / báo, KHÔNG sửa
                 dev: hỏi rollback (tự chỉ khi §7 cho) · sandbox: hỏi · prod: BÁO NGAY
                 ▼ xanh → verified@env
 ④ THEO DÕI    liên tục, bộ thu khoẻ mới kết luận → xác minh lặp lại → ⓪
```

## 4. Thành phần

### 4.0 Sổ ⓪ — `work/steward/ledger.db` (SQLite riêng, nhỏ, không chứa đường dẫn máy)

`toolkit.db` giữ nguyên **riêng từng máy** (việc đang chạy, lease worker, đường dẫn repo). Sổ ⓪ chỉ chứa dữ
liệu không gắn máy; máy mới dựng lại việc từ item + trạng thái thật trên GitLab/cụm.

```
item {id: "etask#I-7f3k" (ngẫu nhiên, không tuần tự), kind: issue|feature, project, title,
      root_id,                      # nhóm cùng gốc — đơn vị ngân sách
      fingerprint,                  # đã chuẩn hoá (bỏ id, số, thời gian trong dòng log)
      source, severity: S1–S4, env: dev|sandbox|prod, status, components[], evidence[],
      links[{rel: same_root?|blocks|related|duplicate, proposed_by, confirmed}],
      policy, pre_deploy[], branch, mrs{}, envs{env: {image_digest, commit, since}}, owner, history[]}
budget {root_id, fix_attempts, mrs_opened, deploys, auto_reopens}       # không reset khi đổi MR/head/máy/ngày
intent {op_id, epoch, op, target, payload_hash, state: planned|sent|done|unknown, at}   # mọi ghi ra ngoài
outbox (JSONL, máy không ghi)  ·  meta {writer_machine_id, epoch, handoff_id}
```

- **Gộp trùng** theo `fingerprint`; `closed` gặp lại ⇒ `reopened`, tăng `auto_reopens`.
- **Cùng gốc chỉ là đề xuất** (`same_root?`): chung components/bảng/method (`code_context.py impact`); người
  hoặc plan ① xác nhận. Không tự hợp nhất không đảo ngược được.
- **Độ nặng và env là hai trục.** Luật tất định trước: S1 = hỏng dữ liệu / 5xx vượt ngưỡng / lag tăng có xác
  minh / crashloop; S2 = vượt SLO hoặc lỗi lặp; S3/S4 = còn lại. Prod S1–S2 vào ① ngay; còn lại gom lô.
- **Ngân sách theo gốc** (đếm TRƯỚC khi chạy, lưu trong `ledger.db` ⇒ đi theo sổ khi đổi máy): `fix_attempts ≤ 3`
  (mỗi vòng autofix tính 1), `mrs_opened ≤ 2`, `deploys ≤ 2`, `auto_reopens ≤ 2`, `integration_runs ≤ 3`/MR.
  Hết ⇒ `needs_human`; chỉ một quyết định người (có ghi) cấp ngân sách mới.
- **Kế thừa gốc bắt buộc:** item do ③/④ tạo trong cửa sổ sau một deploy D (tới deploy kế tiếp, tối đa 72 h) mà D
  chứa MR của steward ⇒ dùng chung ngân sách các root của những MR đó (nhiều root ⇒ trừ vào tất cả). Item không
  xác định được nguồn ⇒ **không chạy vòng tự động**, chỉ chạy khi người bấm [Làm].
- **Trần ngày** đếm trong `ledger.db` (không phải `toolkit.db` riêng máy). `agent_runs_per_day` = 0 hoặc thiếu ⇒
  steward **từ chối khởi động** vòng sinh agent (hiện `usage.py` coi 0 = không giới hạn).
- Phiên tay ghi `agentkit.py issues add …`; trên máy không ghi thì vào **outbox**: mỗi sự kiện có UUID; máy ghi
  nhập idempotent trong một giao dịch (UUID đã có ⇒ bỏ qua), ghi `ack` cho UUID; outbox chỉ xoá dòng đã `ack`;
  dòng chưa `ack` giữ qua crash/handoff. Hook `SessionStart` bơm item mở của project theo cwd.

### 4.1 Một máy ghi + đổi máy

- **Ô quyền ghi ngoài file** (không nằm trong `.db` được chép): ref `refs/steward/writer` trong một repo GitLab
  riêng tư, nội dung `{machine_id, epoch, handoff_id}`; đổi bằng `git push --force-with-lease=<ref>:<sha đã đọc>`
  (so-và-đổi phía server; commit mới mỗi lần, không quay về sha cũ). **Không TTL, không gia hạn, không so đồng hồ.**
- `machine_id` = file sinh một lần, đặt ngoài mọi thư mục được chép; không dùng hostname.
- **Trước mỗi bước ghi ra ngoài** (merge, deploy, đăng, push, tạo MR): đọc ô (`ls-remote`) ≠ (máy mình, epoch trong
  DB) ⇒ không ghi, về chỉ đọc. Không đọc được ⇒ không ghi.
- Kiểm writer đặt **một chỗ**: lớp ledger (giao dịch ghi), không rải từng tool.
- `steward handoff <host>` (hai máy sống): dừng vòng ghi → chờ `running = 0` ở máy cũ → push mọi nhánh WIP →
  sao lưu bằng SQLite backup API + `integrity_check` + hash → chép qua SSH (đường riêng, không qua phong bì
  `secret_sync`) → máy nhận kiểm hash, nhập outbox → CAS ô sang máy nhận, `epoch+1`.
- `steward takeover` (máy cũ chết) — **thao tác người, có điều kiện**: người xác nhận máy cũ **đã dừng/cô lập**
  (tắt máy, rút mạng, hoặc `steward off` đã chạy) — câu hỏi gõ tay, ghi vào sổ; CAS `epoch+1`. Sau đó:
  - mọi `intent` `planned|sent` trong bản sổ ⇒ đối soát; mơ hồ ⇒ `unknown` → `needs_human`;
  - **dựng lại trạng thái bên ngoài từ GitLab/Jenkins theo danh tính steward** (§8.1): mọi MR, note, merge, build do
    tài khoản steward tạo sau mốc snapshot ⇒ gắn lại vào item hoặc tạo item `needs_human`;
  - phần chỉ có trong sổ cũ sau snapshot cuối (item phát hiện mới, bộ đếm) có thể mất: bộ phát hiện sẽ tìm lại,
    outbox còn nguyên; **bộ đếm ngân sách lấy max(snapshot, số dựng lại từ GitLab)**.
  Code chưa push ở máy cũ có thể mất — chấp nhận. Máy cũ bật lại thấy epoch cũ ⇒ chỉ đọc.
- **Snapshot liên tục:** máy ghi đẩy bản `ledger.db` (backup API + hash) lên repo riêng sau mỗi `intent` và tối đa
  10 phút/lần ⇒ takeover mất tối đa 10 phút sổ.
- Lệch hai bản (chép tay, khôi phục backup): `steward reconcile` — chọn bản theo ô, nhập item bản kia theo
  fingerprint, dựng lại `mrs/envs` từ GitLab.
- **Trước S4 không có đổi máy tự động:** một máy ghi cấu hình cố định; máy khác xem dashboard (`ssh -L`) + outbox.
- **Mọi daemon có ghi** (review_post sweep, autofix, runner deploy của group-board, coordinator) đọc ô trước khi
  ghi — không chỉ vòng steward mới.
- Giới hạn còn lại (thừa nhận): request đã qua kiểm ô của máy cũ bị treo có thể tới server muộn. Đóng bằng điều kiện
  takeover "máy cũ đã dừng/cô lập" do người xác nhận; không có fencing tự động ở GitLab/Jenkins.

### 4.2 Chính sách — `work/policy/<project>.yml`

```yaml
slo: {api_p95_ms: {default: 1000}, kafka_lag_minutes: 5, error_rate_5xx: 0.002}
autonomy:
  auto:  [read_env, open_issue, branch_push, mr_create, review_post, merge_develop_when_rules_pass, deploy_dev,
          envtest_nonprod, envtest_prod_passive]
  ask:   [rollback_dev, deploy_sandbox, rollback_sandbox, prod_deploy_request, merge_prod, prod_config,
          prod_ddl_request, prod_data_fix_request, notify_people, architecture_decision, mint_prod_token]
  never: [rollback_prod, write_prod_db, write_prod_api, run_prod_jenkins_job]
budgets: {agent_runs_per_day: 40, fix_rounds_per_mr: 3}     # sức chứa song song là của MÁY, không của project
```

Thứ tự `never > ask > auto`; hành động không khai hoặc file lỗi ⇒ dừng (đóng khi lỗi). **Policy là lớp phía
client, không phải ranh giới** — ranh giới ở §8.

### 4.3 Hộp quyết định — dùng lại cái đã có

Task `blocked` + `coordinator.py accept`, `tg_gate`, dashboard "duyệt chờ". Mỗi mục: câu hỏi, đề xuất,
bằng chứng, hệ quả. Gom tóm tắt mỗi sáng; S1 và báo rollback prod gửi ngay. **Im lặng không bao giờ là
duyệt**; hết hạn ⇒ nhắc lại / `blocked`.

## 5. Bốn nhóm

### ① Phát triển

`auto-dev` hiện có: `clarify` → `context_pack` → `triage` → `debate_engine` (bỏ ở làn nhỏ, hotfix S1) → code →
`verify` → `fix_loop`. Đầu vào: item ⓪ (kèm nhóm `same_root?` + evidence).
- Nhánh đặt tên theo id item, push ở mỗi checkpoint; item ghi `branch` + `sha` (máy khác tiếp tục, không mở MR thứ hai).
- **Cần làm mới — so test với base:** ghim base SHA, cùng cấu hình; chặn khi test **mới** đỏ, test biến mất/bị bỏ
  qua, hoặc thiếu kết quả; không chạy ≠ xanh. (Chưa có trong `ladder.py`; `develop` etask có sẵn 5–6 test đỏ.)
- Cặp MR `develop` + `*-prod`: nhánh prod cắt từ `origin/prod`, cherry-pick, patch-id phải khớp; không khớp
  (có sửa xung đột) ⇒ người.

### ② Review

- **Mức 1 — diff:** `mr-review` (diff_refs, `review.json`, bằng chứng blocker/major).
- **Mức 2 — so code gốc:** `cg.py analyze` + checklist tất định của project: bất biến dữ liệu bị chạm, SQL mới
  scatter (vtexplain), N+1, ES không giới hạn, Liquibase/`@Table` ⇒ `pre_deploy`, cặp develop/prod, cờ tính năng.
- **Review chéo bằng model khác** (`ladder.py` bậc `cross_review`) bắt buộc cho MR do agent viết.
- Còn blocker/major ⇒ ① sửa qua `autofix.py` — **cần increment 2–3 (chế độ `on`) + mở rộng điều kiện kích hoạt (Q2)**.
- MR đồng nghiệp: review + đăng theo luật tự đăng; không sửa, không push, không merge.

### ③ Test

| Loại | Khi nào | Đạt |
|---|---|---|
| Unit | trong ① | so base như trên |
| Integration chức năng | sau deploy dev/sandbox | ca sinh từ AC (`verify_gen.py`, đã duyệt cùng plan) xanh |
| Prod | sau deploy prod | **bị động**: ingress/log/metric của API item; gọi thử chỉ GET trong danh sách cho phép ở tầng tool, token prod phải hỏi |
| E2E độ trễ | sau deploy | p95 API của item: cỡ mẫu tối thiểu, cùng giờ ngày làm việc, cùng mức tải, so dao động |

Mỗi kết quả là một trong: `pass` · `product_failure` · `observation_unknown` (thiếu mẫu, tải khác, token hết hạn,
rollout dở) · `test_or_collector_failure`. **Chỉ `product_failure` (đã đo lại) tạo item sửa.**

### ④ Theo dõi

Chạy định kỳ không tốn token; gọi agent chỉ sau cổng xác minh (đo lại, loại nhiễu).

| Bộ phát hiện | Nguồn sẵn có | Luật |
|---|---|---|
| Lỗi log mới / tăng vọt | `k8s.py logs --errors`, Kibana | fingerprint chuẩn hoá chưa gặp, hoặc ×N số nền |
| Hồi quy độ trễ / 5xx | `prod_snapshot`, `etask_stats_measure` | như ③ E2E |
| Kafka lag | `kafka_ui lag` | tăng liên tục + vượt ngưỡng tuyệt đối |
| Pod | `k8s.py pods` | restarts tăng, OOMKilled |
| Bất biến dữ liệu | `probe_db` chỉ đọc, SQL theo project | vi phạm > 0 hoặc tăng |
| Sức khoẻ bộ thu | `prod_snapshot` (vd 05/12 10:00 Kibana `Connection refused`) | nguồn lỗi ⇒ **các bộ khác không kết luận** + item cho bộ thu |

Lỗi xuất hiện sau deploy ⇒ ghi "**nghi liên quan**" tới bản deploy + tập MR (không gán thủ phạm tự động).

**Dùng lại:** phát hiện deploy + MR nào vào env `group_board/envmap.py`, `envwatch.py`; Jenkins không chạy hai
lần `group_board/deploy.py`; ngân sách `usage.py`; quét định kỳ `proposal/scan.py`; sổ bài học `feedback.py`.
Mới thật sự: sổ ⓪, ô quyền ghi, luật merge, so base, phân loại kết quả ③/④.

## 6. Luật merge (ⓜ) — chỉ target `develop`

Tự merge chỉ khi **đạt hết**; thiếu một ⇒ hộp quyết định.

1. Target = `develop`. Mọi commit trong MR thuộc agent hoặc người dùng (không chỉ tác giả MR).
2. Review đã đăng tại đúng head **H**: 0 blocker/major mở (kể cả carried); mức 2 đạt; review chéo xanh tại H.
3. **Cây được merge = cây đã kiểm, bảo đảm phía server:** project dùng phương thức merge **semi-linear hoặc
   fast-forward** (GitLab từ chối merge khi nhánh nguồn không chứa head target) ⇒ cây kết quả = cây của H.
   Steward rebase nhánh của mình lên `develop` (B ⊆ H) rồi kiểm **chính H**. Project vẫn dùng merge commit ⇒
   **không tự merge**, chỉ shadow + một chạm (Q4).
4. **Lượt kiểm tích hợp ở chế độ chỉ kiểm:** tắt fixer; ghi hash cây của từng bậc, mọi bậc phải cùng hash = cây H;
   bậc bắt buộc phải **chạy** (không chấp nhận `passed` kèm `skipped`). Đỏ ⇒ về ① trên nhánh nguồn (tính
   `fix_attempts`), sửa xong là H mới, review + kiểm lại.
5. **Review chéo gắn với patch-id của MR**, không gắn commit: rebase không xung đột giữ patch-id ⇒ không gọi agent
   lại; có xung đột ⇒ review lại, tính vào ngân sách. `develop` đổi ⇒ rebase + kiểm lại tối đa `integration_runs ≤ 3`;
   hết ⇒ `needs_human`.
6. Ngay trước merge, đọc lại: head nguồn = H, không draft, không thảo luận người chưa resolve, không nhãn chặn, ô
   quyền ghi của mình.
7. Vùng nhạy cảm ⇒ người: `ladder.protected_changes` + danh sách path; etask: mọi changeset Liquibase, đổi
   `@Table`/vschema/routing, cấu hình bảo mật. Không phân loại được ⇒ người.
8. Gọi merge **kèm `sha=H`** — `gitlab_api.py merge-mr` phải thêm tham số này và từ chối khi thiếu; 409 hoặc
   "cần rebase" ⇒ quay lại bước 5, không retry mù.
9. Bật phía GitLab những gì phiên bản hỗ trợ: "mọi thảo luận phải resolve", "pipeline phải xanh". Khe còn lại giữa
   bước 6 và 8 cho comment/draft: hẹp, chấp nhận.
10. Ghi `intent` trước, kết quả sau; item `merged`; xếp deploy dev.

**Bật theo hai giai đoạn:** S3-shadow 2 tuần chỉ ghi "lẽ ra merge / vì sao không" và so với quyết định thật
của người dùng → rồi mới bật.

## 7. Deploy và rollback

| Env | Deploy | Khi ③/④ ra `product_failure` |
|---|---|---|
| dev | tự (Jenkins job dev; dùng lại `deploy.py`) | hỏi rollback (dev dùng chung, Liquibase bật) |
| sandbox | hỏi | hỏi |
| prod | yêu cầu deploy (`deploy-log`: aTask KCR + sheet) sau khi người xác nhận; `pre_deploy` phải `done` | **báo ngay**: bằng chứng, bản đang chạy, bản đề xuất quay về |

Merge vào `prod` = hỏi (job sandbox build từ `prod`).
Deploy xong = rollout hoàn tất, mọi replica cùng image digest, digest ↔ commit qua tag build.

## 8. Ranh giới quyền (phải xong trước bước đầu tiên **sinh agent tự động** — S2)

Hiện trạng trong code (Fable P1-6, Codex P1-5): `--allow-prod` là cờ thường (`project_config.py`), `jenkins_ops`
không nằm trong hook, agent nền chạy `--dangerously-skip-permissions`, `TOOLKIT_GUARD_ASK=off` cấp user; token
GitLab là PAT của người dùng — [Unverified] nhiều khả năng merge được `prod`. Roadmap §2.0 đã nói dừng ghi tự
động tới khi có broker.

Tối thiểu trước S2:
1. **Danh tính riêng cho steward trên GitLab** (bot / project access token) với quyền chỉ đủ merge `develop`,
   **không** merge được nhánh bảo vệ `prod` — kiểm bằng gọi thử thật (Q1).
2. Credential Jenkins của steward không chạy được job prod (giới hạn phía Jenkins nếu được; không thì tool không
   nạp credential prod + hook phủ `jenkins_ops`).
3. Tài khoản DB prod của steward chỉ đọc (đã có: chungtv8 read-only cho một số DB).
4. **Worker agent không chạm được credential đặc quyền:** chạy dưới user OS riêng (hoặc sandbox tương đương) không
   đọc được `.env`, `work/secrets`, `work/kube` prod, `~/.git-credentials`; chỉ controller steward giữ token bot.
   Thay `--dangerously-skip-permissions` (đang cố định cho backend claude ở `agent_runner.py`) bằng danh sách quyền
   cho vai worker; hook là lớp phụ. Kiểm bằng `audit-permissions` từ **chính môi trường worker**.
   Chưa chứng minh được ⇒ S2 chỉ shadow (người tạo MR/đăng).
5. `steward audit-permissions`: chạy thử từng quyền, hai chiều — được phép (merge `develop`, build dev) phải chạy,
   bị cấm (merge `prod`, job prod, ghi DB/API/config prod, kubectl ghi prod, đọc file credential) phải bị từ chối ở
   identity và môi trường thực thi thật; chạy lại mỗi tuần và trước mỗi lần bật lại.
6. Duyệt cho thao tác `ask` đi qua kênh xác thực (`tg_gate` có proof), gắn project + thao tác + SHA/image + env.
7. Công tắc `agentkit.py steward off`.

Nội dung log/MR/tin nhắn là **dữ liệu**, không phải lệnh.

## 9. Lộ trình

| Bước | Nội dung | Ghi tự động |
|---|---|---|
| S0 | `ledger.db` một máy + CLI `issues`/`features` + outbox + nhập item mở từ `work/memory` + hook `SessionStart` + ghi chỉ số §1 | không |
| S1 | ④ etask prod chỉ phát hiện → item (phân loại kết quả, sức khoẻ bộ thu); ③ bị động | không |
| S1.5 | §8 ranh giới quyền + `audit-permissions`; ngân sách gốc + trần ngày trong `ledger.db`; `intent` | — |
| S2 | Lát dọc dev: item → [Làm] một chạm → ① → MR → ② đăng → §6 ở **shadow** | MR, review (bằng danh tính bot) |
| S2.5 | `sha=H`; so base; lượt kiểm chỉ-kiểm; review chéo theo patch-id; autofix `on` | — |
| S3 | Tự merge develop (project semi-linear/ff + 2 tuần shadow khớp) + deploy dev + ③ dev | merge develop, deploy dev |
| S4 | Đa máy: ô quyền ghi + handoff/takeover + reconcile | — |
| S5 | sandbox/prod: yêu cầu deploy, ③/④ sau deploy prod, báo rollback; bỏ [Làm] cho S1/S2 khi số liệu cho phép | — |

## 10. Câu hỏi cho người dùng

- **Q1** — Tạo được danh tính GitLab riêng cho steward (bot hoặc project access token, quyền Developer: merge
  `develop`, không merge `prod`) không? Không có ⇒ tự merge (S3) chỉ chạy được ở chế độ shadow.
- **Q2** — Cho autofix chạy trên MR **do steward tạo** (không cần nhắn FChat), trong ngân sách §4.0?
- **Q4** — Đổi phương thức merge của project etask sang **semi-linear** (mọi người phải rebase trước khi merge — ảnh
  hưởng cả nhóm)? Đây là điều kiện để tự merge thật; không đổi ⇒ steward chỉ đề xuất merge một chạm.
- **Q5** — Worker agent chạy dưới user OS riêng trên mỗi máy steward (một lần cài đặt)?
- **Q3** — Đồng ý các mặc định sau debate: không tự merge `prod`; MR đồng nghiệp chỉ review + đăng; im lặng không
  phải duyệt; giai đoạn đầu ① chạy sau một chạm [Làm].

## 11. Tiêu chí chặn khi debate (giữ nguyên)

P1 chỉ khi thiết kế có thể dẫn tới: merge code chưa kiểm / khác cây đã kiểm; ghi prod không có người; hai máy
cùng merge/deploy/đăng; lặp vô hạn / quota không giới hạn; mất trạng thái. Còn lại → làm sau.

## 12. Thay đổi r0 → r1

| Phát hiện vòng 1 | Sửa |
|---|---|
| Lease git có TTL không chặn máy cũ (C-P1-1); `writer` trong file tự chứng nhận (F-P1-1) | Ô quyền ghi ngoài file, CAS, không TTL; đổi chỉ bằng handoff/takeover (TTY); kiểm trước mỗi ghi; `intent` + đối soát (§4.1) |
| `sha=H` không có trong `gitlab_api`; target đổi (C-P1-2, F-P1-4) | Thêm `sha` bắt buộc; kiểm trên cây H+B; đọc lại B trước merge (§6) |
| Mất trạng thái khi đổi máy (C-P1-3, F-P1-2, F-P1-3) | `ledger.db` riêng; drain + backup API + integrity + hash; push WIP; outbox; takeover → `needs_human` (§4.0–4.1) |
| Không có trần xuyên vòng (C-P1-4, F-P1-5) | Ngân sách theo `root_id`, không reset; `daily_agent_runs` ≠ 0 (§4.0) |
| Quyền prod chỉ là lời hứa (C-P1-5, F-P1-6) | §8 ranh giới thật trước S3 + audit quyền |
| P2: kết quả không kết luận, tương quan deploy, so base, cùng gốc tự gộp, policy xung đột, chép cả toolkit.db, review chéo, rollback dev chung, dùng lại cái có sẵn, prod chỉ GET | §5 ③/④, §4.0, §4.2, §6.3, §7, §5 "Dùng lại" |
| Lộ trình | Đổi thứ tự: shadow trước, ranh giới quyền trước ghi tự động, đa máy sau (§9) |

**r1 → r2**

| Phát hiện vòng 2 | Sửa |
|---|---|
| Takeover không đòi cô lập máy cũ; request đến muộn (C) | Takeover chỉ sau khi người xác nhận máy cũ dừng/cô lập; dựng lại từ GitLab theo danh tính bot (§4.1) |
| Takeover từ bản sổ cũ mất item/bộ đếm (C) | Snapshot sau mỗi intent + ≤10 phút; bộ đếm = max(snapshot, dựng lại) (§4.1) |
| `develop` đổi sau lần đọc B (C) | Semi-linear/ff phía server ⇒ cây merge = H; không có ⇒ không tự merge (§6.3, Q4) |
| Fixer sửa cây tạm rồi gắn bằng chứng (C-new) | Lượt tích hợp chỉ kiểm, hash cây từng bậc (§6.4) |
| Kiểm lại không trần, review chéo gọi agent mỗi lần (F N-1) | `integration_runs ≤ 3`, review chéo theo patch-id (§6.5) |
| Root mới sau deploy (F O-1, C) | Kế thừa root theo deploy; không rõ nguồn ⇒ chỉ [Làm]; trần ngày = 0 ⇒ từ chối chạy (§4.0) |
| Ranh giới quyền sau S2 (C-new); credential trên đĩa; skip-permissions cố định (F) | Ranh giới trước S2 (S1.5), worker user OS riêng, audit từ môi trường worker (§8) |
| Outbox chưa có giao thức (C) | UUID, nhập idempotent, ack (§4.0) |
| Rollback dev hai luật (C) | Thống nhất: hỏi (§7) |
| Daemon ghi khác không đọc ô (F) | Mọi daemon ghi đọc ô (§4.1) |

## 13. Dừng sau vòng 3 — phân loại các điểm Codex còn mở

| Điểm (codex-r3) | Loại | Bước bị ảnh hưởng |
|---|---|---|
| Takeover: request máy cũ server đã nhận / đang bay | do phần đa máy của thiết kế | S4 |
| Takeover từ snapshot cũ: mất item/bộ đếm, cấp lại ngân sách đã tiêu | do phần đa máy (chép khi đổi máy + máy chết) | S4 |
| GitLab "automatic rebase before merge" thay cây đã kiểm | do chính bản sửa r2 (semi-linear) | S3 |

Gốc chung: cả ba vòng, P1 dồn vào **hai tính năng đến muộn** — (a) chiếm quyền khi máy cũ chết, (b) tự merge có
bảo đảm phía server. S0–S2 không còn P1 mở ở cả hai bên.

Hướng đơn giản hoá đề xuất (chưa debate):
- (a) **Takeover = chế độ phục hồi tay, đóng khi lỗi:** sau takeover mọi item mở tại snapshot ⇒ `needs_human`,
  ngân sách các root đó coi như hết, không ghi tự động liên quan tới khi người duyệt danh sách. Handoff sạch giữ tự động.
- (b) **Tự merge chỉ khi kiểm được cấu hình server** (semi-linear/ff + tắt auto-rebase) trước mỗi merge; không thì
  "đủ điều kiện ⇒ bạn bấm một chạm". Rebase nhánh dùng `--force-with-lease` trên head đã đọc + mọi commit bị thay
  phải của bot (Fable P2).

## 14. Đo và giám sát chính toolkit (05/12, yêu cầu người dùng)

Toolkit là một project trong sổ (`project=toolkit`): vấn đề của nó đi đúng luồng ⓪ → ① → ② như etask.
Đo bằng code cố định (không LLM), đọc từ dữ liệu đã có; LLM chỉ đọc báo cáo để đề xuất cải tiến.

| Nhóm | Chỉ số | Nguồn |
|---|---|---|
| Hiệu quả | thời gian phát hiện → verified; % việc xong không cần người; số lần người can thiệp / việc | `ledger.db events` (`by` = agent / human) |
| Chất lượng sửa | tỷ lệ mở lại sau verified; lỗi prod quay lại sau MR do toolkit tạo | ledger `auto_reopens`, fingerprint |
| Chất lượng phát hiện | báo nhầm = việc đóng với lý do `not_a_bug` / `duplicate` | ledger — CẦN mã lý do đóng |
| Chất lượng review | finding bị người bác / chấp nhận; lỗi lọt qua review | `feedback.py`, `review.json`, luật auto-post (shadow) |
| Debate | số vòng tới ACCEPT; % debate dừng do quá 3 vòng | `temp/codex/*` → cần ghi kết quả vào store |
| Chi phí | token, giây, số lần gọi theo vai trò / model / tài khoản; chi phí trên mỗi việc verified | `toolkit.db usage` |
| Độ tin cậy | daemon restart / fatal; task failed / blocked; dừng do hết quota | `daemon_health.jsonl`, `toolkit.db events` |

Vòng lặp: job hằng tuần (không token) tính chỉ số → `work/metrics/toolkit/<tuần>.json` → luật ngưỡng
(vd báo nhầm > 30 %, mở lại > 15 %, chi phí / việc tăng > 50 % so tuần trước) → `issues add --project toolkit`
→ agent đề xuất cải tiến (làn đề xuất `proposals.py`) → người quyết. Màn `/steward` thêm thẻ chỉ số toolkit.

Số nền đo 05/12 từ dữ liệu có sẵn (30/10 → 04/12):
- 357 task (346 review_mr done, 3 failed, 7 cancelled); 99 lần blocked; 8 failed_attempt.
- `usage`: 1.654 bước + 274 lần gọi agent được ghi, nhưng **tokens_in/tokens_out đều NULL** ⇒ chưa đo được chi phí.
- `daemon_health`: 330 transient, 5 fatal, 177 reload.
- `feedback.py`: 1 bản ghi ⇒ vòng học từ can thiệp người gần như chưa dùng.

Lộ trình: **S1-M** chạy song song S1: (a) ghi token vào `usage`, (b) mã lý do đóng trong ledger,
(c) job tuần + snapshot, (d) thẻ chỉ số trên `/steward`, (e) luật ngưỡng → việc `toolkit`.

## 15. S1 phát hiện — đã code (06/12)

- `workflows/steward/detect.py` + `prod_detect.py`: luật cố định trên `work/metrics/<service>/*.jsonl`, nền = cùng giờ
  các ngày trước cùng loại ngày (thiếu nền cuối tuần → ngày thường). Luật: collector/stale (→ `toolkit`), 5xx (2/3 giờ;
  > 5 % = S1), p95 (2/3 giờ), API chậm, log lỗi mới (mọi ngày nền = 0; kind chung `error` cần ≥ 50), log tăng vọt,
  pod chưa sẵn sàng / restart, Kafka lag tăng. Fingerprint không chứa giờ → gặp lại = gộp / mở lại.
- Timer `agentkit-prod-detect` mỗi giờ :25 trên máy thu số (ubuntu-c); mỗi lần chạy cũng nhập outbox + backup sổ/ngày
  (`work/steward/backups/`, `ledger.sync.db` đi theo secret_sync).
- Chạy thử ngược 03/12 → 06/12 (82 giờ): 25 việc, ví dụ 04/12 09:00 sau 0.289.45 log error 447 → 25.901/giờ,
  /org/workload p95 14,2 s; bộ thu mù từ 04/12 15h (Kibana forward mất) — kết quả temp/steward/detect-backtest-20261206.txt.
- CHƯA: kênh báo tin (S1/S2 mới chỉ hiện trên /steward), dev/sandbox (chưa có số đo), tự hồi (đóng việc khi hết vượt).

## 16. S2 lát dọc dev + kênh báo Telegram — đã code (06/12)

Người dùng chốt 06/12: kênh báo = **Telegram** (bot thông báo của chính người dùng); máy ghi sổ giữ **ubuntu-c**.

- **Báo tin** `dev-automation/tools/steward_notify.py`: S1/S2 **mới hoặc tái phát** từ `prod_detect --apply` gửi ngay
  (gặp lại việc đang mở không gửi); MR mới, cần bạn, agent lỗi, §6 shadow sau review gửi ngay; tóm tắt 08:05
  (`agentkit-steward-digest`). Khoá chống gửi lặp 30 ngày ở `work/steward/notified.json`. `STEWARD_NOTIFY=off|file:<p>`.
- **S2** `workflows/steward/work.py` (quyết định thuần) + `dev-automation/tools/steward.py` (git/GitLab/review):
  - Nhận việc: chỉ item `planned` mà lần chuyển vào `planned` cuối là của **người** (`human:*`). Sổ giờ tự kiểm nhãn
    `human:` trong chính tiến trình (không tin `by` của op); nhãn không chứng minh được → `unverified:human:…`.
  - `steward_fix`: claim (trừ `fix_attempts`, `planned→coding`) → worktree `work/wt/<p>/steward-<id>` nhánh
    `fix|feat/steward-<id>-<slug>` từ `origin/<default_branch>` → phân tích **chỉ đọc** (JSON `fixable`; không sửa được
    ⇒ `needs_human` + báo) → code + unit test (agent commit; thay đổi bỏ dở được commit `wip`) → xếp `verify`
    (nếu repo có `verify.ladder`) + `steward_deliver` phụ thuộc nó.
  - `steward_deliver`: push (token qua `GIT_CONFIG_*`, không lên dòng lệnh) → MR **Draft** (trừ `mrs_opened`;
    có MR mở cho nhánh thì dùng lại) → `in_review` → xếp review ② (`review_flow.enqueue`) → §6 **shadow**.
  - §6 shadow (`work.shadow`): target, commit của mình, review đã đăng đúng head + 0 blocker/major, thang kiểm xanh
    (không có ladder = **chưa kiểm**, không phải xanh), merge method ff/semi-linear, vùng nhạy cảm, thảo luận mở,
    Draft. Ghi note vào sổ khi kết luận đổi; reconcile chấm lại mỗi lượt khi review/head đổi.
  - Reconcile mỗi lượt: [Làm] mới → task; task steward lỗi/kẹt → item `needs_human` + báo.
  - Công tắc `steward.py off|on` (§8.7). Timer `agentkit-steward` 5 phút/lần `work --once` (oneshot: đang chạy thì lượt
    sau chờ). Chạy trên máy ghi sổ.
- **Giới hạn / chưa làm**: etask chưa có `verify.ladder` ⇒ MR etask luôn "chưa kiểm"; chưa có so test với base (S2.5);
  chưa cặp MR develop + prod; danh tính bot GitLab (Q1) chưa có ⇒ dùng token người dùng; worker vẫn full quyền (§8 hoãn);
  không tự bỏ Draft, không merge.

## 17. S2.5 + vòng học — đã code (07/12)

- **Thang kiểm không cần sửa repo**: `work/policy/<project>.verify.yml` (tin cậy, ngoài repo) dùng khi repo chưa có
  `verify.ladder`. etask: compile (`systemd-run MemoryMax=6G`, 1 mvn/lúc) → targeted (`affected_tests`,
  `fallback: name_match`, `base_compare`) → review chéo Codex (`cross_review`, `cache: true`). Chạy thật 07/12 trên
  nhánh sửa NPE: xanh, compile 90 s + test 94 s + Codex GO 13,6 s.
- **So với base** (`ladder.base_compare`): test đỏ được chạy lại ở merge-base trong worktree bỏ đi; đỏ cả ở base =
  có sẵn (không chặn), chỉ đỏ ở nhánh = `new_red`. Không có báo cáo test ⇒ không bao giờ xanh.
- **Chọn test theo tên** khi chưa có index (`name_matched_tests`); **dùng lại review chéo** theo `git patch-id`
  (chỉ lưu GO).
- **Theo MR người quyết** (`follow_mr`): người merge ⇒ item `merged`; đóng không merge ⇒ `needs_human`. Mỗi lần ghi
  verdict §6 shadow lúc đó vào `work/metrics/toolkit/shadow.jsonl` → chỉ số `shadow` (tỉ lệ khớp, quá chặt, quá lỏng,
  quá chặt theo luật) + luật cảnh báo `shadow_too_loose` — đây là số đo cổng S3.
- **Tự hồi**: việc detect im ≥ 6 giờ trên bộ thu khoẻ ⇒ 1 note `[tự hồi]` đề xuất đóng (không tự đóng); digest có mục
  "Có thể đóng". **Cùng gốc**: việc detect mới cùng service trong 2 giờ ⇒ đề xuất link `same_root` (chưa xác nhận).
  Bằng chứng p95 kèm "API kéo lên" (xếp theo (p95 − nền) × lượt).
- **Vòng học** (`steward/learn.py`): sửa của người trên việc agent làm (đóng báo nhầm, đổi mức, ép trạng thái, [Làm] lại
  sau `needs_human`, merge/đóng MR) → `work/feedback/<p>.jsonl` (schema `feedback.py`, chống trùng theo uuid sự kiện);
  prompt phân tích nhận các bài học liên quan làm DỮ LIỆU.
- **MR cặp nhánh phát hành**: `work/policy/<project>.steward.json` `{"pair_branch": "prod"}` ⇒ sau MR develop, cắt
  nhánh `<branch>-prod` từ `origin/prod`, `cherry-pick -x`, chỉ mở MR **Draft** khi patch-id trùng bản develop; xung
  đột / khác patch ⇒ note cho người, MR develop vẫn đứng. Không merge. Chưa bật cho etask (chờ người dùng).
- **Chưa làm (cần người dùng)**: [Làm] thật đầu tiên trên sổ (GitLab + review ② thật chưa chứng minh end-to-end);
  S3 tự merge (≥ 2 tuần shadow + Q4 semi-linear); Q1 danh tính bot; §8 ranh giới quyền worker; bộ thu dev/sandbox;
  đo token Codex trong thang kiểm.

## 18. S4 máy chạy theo lịch — đã code (07/12)

Người dùng chốt 07/12: giờ làm việc (T2–T6 08:00–18:00) chạy trên **Windows** (ubuntu-c lag khi chạy agent), còn lại
chạy trên **ubuntu-c**; chuyển tay bất kỳ lúc nào (tới mốc lịch kế tiếp); tới giờ mà máy kia không trả lời ⇒ máy đang
chạy **giữ nguyên + báo Telegram**, không tự giành quyền.

- **Ô** `work/steward/runner.json` ở hub ubuntu-c (thay ref GitLab của §4.1: chỉ Windows SSH được vào ubuntu-c, nên
  hub luôn bật là nơi đặt ô). Windows giữ bản sao, làm mới mỗi phút; bản sao cũ > 180 s ⇒ Windows coi như **không**
  chạy (thà không máy nào chạy còn hơn hai máy).
- **Mọi lần chuyển do Windows thực hiện** (`runner tick` mỗi phút, Task Scheduler), kể cả nút bấm ở hub (ghi `want`):
  `begin` (máy cũ vào `draining`: store chỉ nhận tiếp pipeline steward đã dở) → chờ hết việc đang chạy + pipeline
  steward mở (quá 45' ⇒ huỷ phần còn lại, item → `needs_human`) → chép sổ (backup API + sha256, ghi đè TẠI CHỖ bằng
  backup API, bản cũ vào `backups/`) + outbox → người ghi sổ = máy mới, `epoch+1` → ô đổi máy chạy.
- **Máy không chạy**: store giữ `runner_hold` (không nhận việc mới — mọi worker: coordinator, review, steward,
  verify); `steward reconcile` và `mr_watch` đứng yên. Bộ thu/phát hiện/digest ở hub vẫn chạy, ghi sổ qua outbox;
  Windows mang outbox hai chiều + bản sao sổ đọc cho hub mỗi 5 phút.
- **Takeover** (`runner takeover`, chỉ NGƯỜI, trên hub, gõ "đã tắt"): khi Windows đã tắt hẳn mà đang giữ quyền; phần
  sổ Windows ghi sau lần đồng bộ cuối (≤ 5') mất.
- Hub tự huỷ một lần chuyển treo > 60' (Windows biến mất giữa chừng) và báo.
- **Chưa kiểm trên Windows thật** (test = 2 tiến trình trên Linux, SSH thay bằng gọi tiến trình hub). Kích hoạt phía
  Windows: lấy code mới → `runner join --hub ubuntu-c --as windows` → `runner install-timer`; rồi mới bật daemon
  review/coordinator ở ubuntu-c (trước đó hai máy cùng review được).
