# CLAUDE.md

Agent-first monorepo: bộ **skill cho Claude Code** tự động hoá công việc dev/quản lý task.
Mục tiêu: giải phóng người dùng khỏi công việc lặp lại (đọc task → code → MR → review → báo tester).

> Đây là file ngữ cảnh nhẹ, nạp mỗi phiên. KHÔNG cần chạy `/prime` cho công việc thường ngày —
> chỉ dùng `/prime` khi muốn khám phá sâu toàn bộ codebase lần đầu (nó nạp ~40k token).

## Bố cục

```
.claude/
  commands/                 # Slash commands (/list-tasks, /review-mr, /fix-bug, ...)
  skills/
    dev-automation/         # Azure DevOps + GitLab: task → branch → code → MR → review → notify
    atask-automation/       # aTask: task/sprint/checklist/analytics (PAT auth)
    fork-terminal/          # Spawn agent khác (Claude/Codex/Gemini) ra terminal mới
    skill-scaffold/         # Meta-skill: trích tool từ app khác → sinh skill mới
    security-audit/         # Quy chuẩn bảo mật + máy quét offline repo sản phẩm (endpoint, secret, cấu hình prod…)
    mr-review/              # Hàng đợi review MR: worktree đúng diff_refs → review.json → DUYỆT → đăng
  hooks/guard_write.py      # PreToolUse: lệnh ghi/notify/đọc secret → hỏi (headless → chặn)
.claude-plugin/ .codex-plugin/   # manifest plugin (Orca/Claude/Codex nhận skill ở .claude/skills)
.env                        # Token + cấu hình (KHÔNG commit). Mẫu: .env.sample
temp/                       # Output tạm (đã gitignore)
```

Mỗi skill có: `SKILL.md` (trigger + workflow + routing) · `cookbook/` (chi tiết) · `prompts/` · `tools/` (Python).

Code mới đặt trong package `.claude/skills/_runtime/agent_skill_toolkit/` (`core` · `integrations` · `workflows`),
skill chỉ là vỏ: tool gọi `_runtime/bootstrap.py` rồi import đủ namespace — xem `docs/design/agent-ecosystem.md §B`.

## Workspace đa project

Repo này là **toolset dùng chung**. Workspace project sống ở `./work/` (trong repo, đã **gitignore** → thấy được nhưng không commit):
- `./work/projects.json` — registry: project → `{gitlab_project_id, azure_project, clone_dir, stack, environments, ...}`.
- `./work/gitlab/<group>/<repo>/` — bản clone chính của từng repo, đúng đường dẫn GitLab (vd `./work/gitlab/idaas/etask`).
- `./work/wt/<project>/<tên>/` — worktree (Orca/agent) tách khỏi clone chính (vd `./work/wt/etask/etask-pr7c`).
- `./work/cache/` — bare repo cho review MR + codegraph seeds (tool tự quản).
- `./work/proj.sh` — switcher cho terminal con người (`source` rồi `proj <name>`).
- `./work/platforms.json` — môi trường DÙNG CHUNG (config-cloud, cụm k8s, kubeconfig/context). Project khai
  `"platform": "<tên>"` → lớp thấp nhất khi resolve (platform env < project stack < project env).
- `./work/kube/` — kubeconfig; registry trỏ bằng `work:kube/<file>` (đi theo thư mục, không phụ thuộc máy).
- `./work/memory/` — **kiến thức bền mang theo được** (zip thư mục sang máy khác vẫn còn). Ghi fact bền
  (môi trường, bẫy, quyết định của người dùng) vào ĐÂY + 1 dòng trong `work/memory/MEMORY.md`, không chỉ
  vào auto-memory của máy. **Việc còn mở** (lỗi chưa sửa, MR chưa merge, tính năng dở, quyết định chờ) → sổ
  steward (`issues add`), KHÔNG ghi thành dòng "chưa xong" trong memory; memory chỉ giữ kiến thức bền + trỏ id sổ.
  Chỉ mục được nạp ngay dưới đây (máy chưa có `work/` thì bỏ qua):

@work/memory/MEMORY.md

**Output tạm (log build/test, kết quả Codex, prompt, file khảo sát) → `temp/`, KHÔNG ghi ra gốc `work/`**
(gốc `work/` chỉ chứa registry, clone/worktree, `kube/`, `memory/`). Log test: `temp/logs/suite/`; kết quả
Codex/review: `temp/codex/`. Không redirect cả output `mvn test` (~260 MB/lần) để giữ — giữ bản tóm tắt + đoạn
lỗi; log full chỉ để khi đang soi lỗi. Test etask: `work/etask-suite-run.sh <base> <branch>` (đã theo quy ước này).

> Tool đọc registry tại `<repo>/work/projects.json` (đè bằng env `WORK_DIR` nếu cần).

Chuyển project = export `GITLAB_PROJECT_ID` / `AZURE_DEVOPS_PROJECT` (env đè `.env` — đã verify).
Agent: đọc `projects.json`, **prefix env inline** mỗi lệnh, vd:
`GITLAB_PROJECT_ID=123 AZURE_DEVOPS_PROJECT=My-Project python3 gitlab_api.py list-mrs`.
Chi tiết: `dev-automation/cookbook/multi-project.md`.

**Mở phiên NGAY TRONG repo/worktree** (`work/<repo>`, `work/gitlab/<group>/<repo>`, worktree Orca): đặt env
`CLAUDE_CODE_PLUGIN_DIRS=<gốc toolkit>` → Claude nạp toolkit như plugin TẠI CHỖ (không sao chép): skill
`agent-skill-toolkit:*`, lệnh `/agent-skill-toolkit:<lệnh>`, hook `guard_write.py` (ở chính gốc toolkit plugin tự
tắt — `enabledPlugins` trong `.claude/settings.json`). Gọi tool bằng `python <gốc toolkit>/agentkit.py <tool>`; thiếu
`--project` thì tool tự nhận project từ thư mục hiện tại (clone hoặc worktree của nó trong registry).
`python agentkit.py workspace discover` → bản nháp registry cho clone chưa khai (`temp/registry-draft.json`,
chỉ đọc) · `workspace apply --draft F [--only k1,k2]` [WRITE] · `workspace where [DIR]`.

## Chạy tool Python

- **Cách gọn nhất — một entry point:** `python agentkit.py <tool> [args]` (chạy từ gốc repo, không cần
  `cd`). `--list [chuỗi]` xem tool có sẵn · `--where <tool>` xem file nào sẽ chạy. Tên trùng giữa các
  skill (`config`) phải ghi rõ `<skill>:<tool>` — agentkit từ chối đoán. Nó cũng đặt thư mục tools của
  skill sở hữu **lên đầu** `sys.path` nên tool luôn import đúng `config` của mình.
- Tool **chỉ dùng stdlib** (`urllib`), không cần `pip install`.
- Cách cũ vẫn chạy y nguyên: `cd` vào `tools/` của skill rồi gọi. Windows: `python` · macOS/Linux: `python3`.
- Config đọc từ `.env` ở gốc repo (tự dò ngược tối đa 5 cấp thư mục).
- Tool trả JSON; lỗi trả `{"error": true, "status": ..., "message": ...}` — đọc và xử lý, đừng coi là crash.

### dev-automation (`.claude/skills/dev-automation/tools/`)
```
python config.py                                   # kiểm tra .env
python azure_devops.py get <id>                    # đọc work item
python azure_devops.py list [email]                # task được giao (@Me nếu trống)
python azure_devops.py state <id> <New|Active|Resolved|Closed>   # [WRITE]
python azure_devops.py comment <id> "text"         # [WRITE]
python gitlab_api.py list-mrs [opened|merged|all]
python gitlab_api.py mr-detail <iid>
python gitlab_api.py mr-changes <iid>              # diff (TỐN TOKEN với MR lớn)
python gitlab_api.py mr-discussions <iid>
python gitlab_api.py create-branch <name> [ref]    # [WRITE]
python gitlab_api.py create-mr <source> "title" [target]   # [WRITE]
python gitlab_api.py mr-comment <iid> "body"       # [WRITE]
python gitlab_api.py merge-mr <iid> [--keep-source] [--squash]   # [WRITE] accept/merge MR
python gitlab_api.py update-mr <iid> [--title T] [--description-file F|-] [--target-branch B] [--add-labels L] [--remove-labels L]   # [WRITE] sửa MR (nhãn autofix = mở vòng tự sửa)
python gitlab_api.py whoami                         # user GitLab hiện tại
python gitlab_api.py my-review-mrs [reviewer|assignee|both]   # MR gắn tên tôi (toàn project)
python mr_watch.py [--who ...] [--interval 300] [--once] [--no-spawn] [--mode store|terminal]   # poll MR gắn tên tôi → xếp task review_mr vào store (mặc định; `review_flow.py work` chạy) · terminal = mở Claude như cũ
python supervise.py --name N [--no-reload] -- <lệnh daemon>   # GIỮ DAEMON CHẠY: thoát/lỗi → tự chạy lại (2→60 s); commit mới/.env/agents.json đổi → chạy lại để dùng code mới
python orca_tabs.py list | ensure [--dry-run]   # daemon chạy thành TAB Orca nhìn thấy được: mở lại tab nào mất supervisor (work/daemon_tabs.json, riêng từng máy); timer OS gọi ensure mỗi phút → Orca bật lại là tab về
python daemon_common.py status   # tình trạng các daemon (last event: started/transient/fatal/recovered) từ temp/daemon_health.jsonl
python ../auto-dev/tools/verify.py plan|start --repo DIR [--base B] [--spec F] | work [--once] | status   # THANG KIỂM: build→test liên quan→suite→review chéo, tự sửa tới xanh (spec đọc từ base ref; không chạy trên nhánh mặc định)
python ../auto-dev/tools/refactor.py survey --repo DIR [--depth 2] | ratchet check|init|tighten --repo DIR | program new|approve|status | snapshot|metrics record --rung R   # LÀN LỚN: khảo sát module/vòng phụ thuộc/điểm nóng + bánh cóc kiến trúc (ngoại lệ chỉ giảm; bậc `kind: ratchet` trong thang kiểm)
python ../auto-dev/tools/proposals.py scan --repo DIR [--enqueue] | new --repo DIR --question Q | go <id> | decide <id> accept|reject --reason R   # LÀN ĐỀ XUẤT: quét tuần (không token) → [Làm] → debate → ADR → bạn quyết
python ../auto-dev/tools/accounts.py [--json]   # TÀI KHOẢN agent (work/agents.json, gồm tài khoản Orca): đang làm gì + dung lượng còn lại (đọc thẳng Anthropic bằng access token của từng tài khoản, 5 phút/lần, KHÔNG gia hạn token; không được thì số của Orca · `--orca-only`)
python ../auto-dev/tools/claude_token.py setup <acct> [<acct>...] | check [<acct>] | list   # TOKEN DÀI HẠN cho tài khoản agent, MỘT lệnh: setup-token (config tạm) → bắt token → work/secrets/claude-<acct>.token → agents.json env_files → chạy thử · trên dashboard: nút 🔗 dưới mỗi tài khoản Claude = cùng luồng không cần terminal (link đăng nhập → dán code vào web)
python ../auto-dev/tools/coordinator.py work [--parallel N] [--once] | board | accept <id> [--lane L] | capacity [N] | usage [PCT] | budget [--daily-agent-runs N]   # ĐIỀU PHỐI mọi loại việc trong store (giới hạn song song toàn cục, phụ thuộc, khoá repo) + bảng tiến độ
python taskstore.py summary | list [--status ...] | show <id> | events [<id>] | add <kind> <ref> | unblock|cancel <id>   # store bền (temp/toolkit.db): task, lease, checkpoint, dừng khi hết quota → chạy tiếp
python issues.py add --title T [--project P] [--severity S1..S4] [--env E] [--fingerprint F] | list | show <id> | status <id> <to> | note | link | ask | decisions | context   # SỔ STEWARD ⓪ (work/steward/ledger.db): vấn đề + tính năng mỗi project, gộp trùng, ngân sách theo gốc, quyết định chỉ người trả lời (docs/design/repo-steward.md); màn quản lý = dashboard /steward; hook SessionStart bơm việc mở của project theo cwd. Đóng việc cần `--code fixed|not_a_bug|duplicate|obsolete|handed_off|wontfix`. Thấy vấn đề chưa sửa ⇒ `issues add` trước khi kết thúc lượt
python prod_detect.py run [--service S] [--apply] | install-timer   # PHÁT HIỆN ④ (S1): luật cố định trên work/metrics/<service>/ (5xx, p95, API chậm, log lỗi mới/tăng vọt, pod, Kafka lag, bộ thu mù/ngừng) so cùng giờ các ngày trước; etask-capacity theo SLO tuyệt đối (TẮT mặc định, PROD_DETECT_CAPACITY=on): route THƯỜNG p95>200 ms / NẶNG >1 s, slot tx etask_global >40 (50% của 80), reference lag >60 s, outbox PENDING cũ >60 s → --apply ghi việc vào sổ (gộp theo fingerprint) + nhập outbox + backup sổ/ngày; timer agentkit-prod-detect :25
python etask_capacity.py run [--only api,db] | report [--date D] | compare --deploy <image> [--days 3] | --before D1:D2 --after D3:D4 [--hours 8-17|--all-hours] [--json] | install-timer   # NĂNG LỰC etask prod mỗi giờ :17 (API mọi route, DB 3 host, slot tx, reference lag, outbox, Kafka, pod) → work/metrics/etask-capacity/; compare = bảng trước/sau theo bản deploy (deploys.jsonl etask-stats + pods.image), chỉ đọc file
python steward.py work [--once] | reconcile | start <item> | status | off|on | install-timer   # S2 STEWARD: việc bạn bấm [Làm] (planned do NGƯỜI) → agent phân tích (chỉ đọc) → code+unit test trong work/wt/<p>/steward-<id> → thang kiểm (repo verify.ladder, không có thì work/policy/<p>.verify.yml; so test đỏ với base) → push → MR Draft (+ MR cặp nếu work/policy/<p>.steward.json pair_branch, chỉ khi patch-id trùng) → review ② → luật merge §6 SHADOW (chỉ ghi, không merge; người merge/đóng ⇒ so khớp shadow, ghi vòng học work/feedback); timer agentkit-steward 5'; chạy trên máy ghi sổ
python runner.py status | switch <máy> | schedule [--from 08:00 --to 18:00] | tick | join --hub ubuntu-c --as windows | takeover | install-timer   # MÁY CHẠY theo lịch (S4): T2–T6 08–18h Windows, còn lại ubuntu-c; ô work/steward/runner.json ở hub ubuntu-c, Windows tick mỗi phút qua SSH tự chuyển (chờ pipeline steward xong ≤45', chép sổ+outbox, epoch+1); máy không chạy = store không nhận việc mới, steward/mr_watch đứng yên; máy kia không trả lời ⇒ giữ nguyên + Telegram
python steward_notify.py test | digest [--send] | install-timer   # BÁO TIN steward qua Telegram của bạn: S1/S2 mới/tái phát (prod_detect), MR mới, cần bạn, agent lỗi; tóm tắt 08:05 (agentkit-steward-digest); STEWARD_NOTIFY=off để tắt
python toolkit_metrics.py run [--days 7] [--write] [--alert] | show | install-timer   # ĐO CHÍNH TOOLKIT (§14): sổ (báo nhầm, mở lại, tự xong, tới verified), agent (lượt, token, USD), daemon, feedback → work/metrics/toolkit/<tuần>.json; --alert = luật ngưỡng → việc `toolkit` trong sổ; thẻ chỉ số trên /steward
python dashboard.py serve [--port 8765] [--read-only]   # GIAO DIỆN WEB (127.0.0.1): việc, tài khoản, review MR, duyệt chờ, daemon, lệnh từng chức năng + FORM CÀI ĐẶT — mở link có #key=… mà lệnh in ra (không key = chỉ xem)
python capabilities.py list [--group local|host|owner] | show <id> | check | render   # DANH MỤC CHO THÀNH VIÊN NHÓM: nguồn docs/team/capabilities.json → CAPABILITIES.md (hướng dẫn = TEAM-GUIDE.md, tài liệu md, không có trang web); check = mọi skill/lệnh/tool/@bot nhắc tới phải tồn tại; sửa json/TEAM-GUIDE xong chạy render (test so bản commit)
python toolkit_settings.py list | set KEY VALUE   # cùng danh mục cài đặt ở terminal (chỉ khoá KHÔNG bí mật; set = [WRITE], báo tab cần restart)
python status.py [--json] [--section daemons,runs,queue,approvals,feedback]   # BẢNG TRẠNG THÁI tổng hợp: daemon + pipeline run đang mở + queue + approval chờ + feedback stats
python prod_snapshot.py auto | hour [--hour "YYYY-MM-DD HH"] | day [--date D] | report [--from D] [--to D] | compare --before D1:D2 --after D3:D4 [--hours 8-17] | note "<mốc>"   # SỐ ĐO PROD BỀN + so trước/sau (cùng giờ, ngày làm việc, cùng mức tải, so dao động) (chỉ đọc; Kibana ingress+log app, Kafka UI, kubectl) → work/metrics/<service>/; timer systemd user agentkit-prod-snapshot mỗi giờ :07
python prod_snapshot.py --service etask-stats auto   # MÀN THỐNG KÊ etask prod: ingress từng API + lỗi log + LƯU THÔ dòng MEASURE/ES allocation mỗi giờ → work/metrics/etask-stats/ (timer agentkit-etask-stats :12)
python etask_stats_measure.py api|compare --before D1:D2 --after D3:D4|measure|alloc [--from D] [--to D]   # phân tích: bảng API (TB, %>1 s, 5xx), trước/sau, X3/W1'/U2 từ MEASURE, took ES allocation
python k8s.py doctor|contexts                       # kubectl (PATH/Lens) + kubeconfig có trên máy — không gọi mạng
python k8s.py access|pods|deploys|events|describe|logs|get --project P --env E   # READ-ONLY; hoặc --context C --kubeconfig F [-n NS]
python k8s.py forwards [--listening]               # port-forward đã lưu trong Lens: cluster/context, svc, cổng local, đang mở?
python dbeaver.py list [--q t] [--folder PROD] | show "Folder/Tên" | forwards   # metadata DBeaver (KHÔNG đọc credential)
python dbeaver.py probe "Folder/Tên" --sql "select …"   # qua probe_db; user/pass từ env DB_USER/DB_PASSWORD; PROD = chỉ đọc
python dbeaver_bundle.py collect --label L | check [--only ENV] | build | install | doc [--out F]   # MỘT project DBeaver "Kyta" gộp từ mọi máy (work/dbeaver/catalog.json): Env/Sản phẩm, forward cổng cố định; install = [WRITE] (đóng DBeaver trước); doc → work/memory/db-connections.md
python podfwd.py start <pod/x|svc/x|deploy/x|"-l app=db"> <local>:<remote> --project P --env E [--name N]   # forward nền, tự nối lại
python podfwd.py start-saved --project P --env E | --platform econtract [--group sandbox|prod|uat] [--only a,b] | list | stop <name|all> | logs <name>   # PROD cần --allow-prod (hook hỏi); forward cấp platform = cổng cố định 1xxxx sandbox / 2xxxx prod / 3xxxx pod
python podfwd.py fetch <pod|"-l sel"> <path-trong-pod> [--to DIR]   # oc rsync pod -> work/pods/ (đọc code/config đã deploy)
python code_context.py callers|impact|locate <symbol> | affected <file>... | trace < stack.txt | status --repo DIR   # NGỮ CẢNH CODE: CodeGraph khi index mới (cũ → sync), không thì grep; luôn ghi source
python cg.py prepare <worktree> --project-id <id> | analyze <worktree> --base B --head H --out F   # codegraph cho worktree: copy seed + sync (giây), method bị sửa, nơi gọi ngoài diff, test bị ảnh hưởng
python vpn.py status | up | ensure | down | watch    # FortiVPN (macOS/Linux: openfortivpn; Windows: FortiClient). status exit 0 = mạng nội bộ OK
python k8s.py logs ... deploy/NAME [--since 30m] [--errors -C 3] [--grep RE] [--previous]   # gộp log mọi pod của deploy; --errors bắt text/JSON/glog
python jenkins_scan.py scan | show [--project P] | apply [--only k1,k2]   # NHÁNH TỪNG MÔI TRƯỜNG từ Jenkins: quét mọi job (config inline, prod 403 → log build), thư mục gốc → env (DEMO=demo, DEV-K8S=dev, Special-SANBOX=sandbox, PROD-KYTA-NEW=prod…); apply [WRITE] ghi environments.<env>.jenkins.job/branch(/jobs) + deployed_branch vào projects.json
python jenkins_ops.py render|create [--update]|tags|run --action status|restart|rollback|scale [--tag x.y.z] [--replicas N] [--wait] [--via auto|ops|swap] --project P --env E   # RESTART/ROLLBACK/SCALE k8s QUA JENKINS khi không có quyền k8s: job <job>-ops cạnh job build (dùng lại agent + kubeconfig credential), sinh từ registry; chưa có job ops → swap = tạm thay <script> job build, chạy, LUÔN khôi phục + so khớp (backup work/jenkins/backups/); create/run = [WRITE]
python changelog.py config|generate [--project P] [--write] | watch [--project P] [--dry-run] | publish [--project P] [--dry-run] | status | install-timer [--every 30]   # CHANGELOG Keep a Changelog cho MỌI repo (phiên bản = tag build prod*, [Unreleased]; cấu hình `changelog` trong projects.json, thiếu thì tự nhận) → work/changelogs/<P>/CHANGELOG.md (etask: repo:CHANGELOG.md); timer agentkit-changelog 30' (mặc định TẮT, chỉ project có changelog.auto=true) chỉ sinh lại khi nhánh release/tag đổi; project có changelog.publish (etask) → tag build mới có thay đổi thì commit qua API vào chore/changelog-<ver> + MR vào nhánh release [WRITE], không merge
python notifier.py started|mr-created|review-done|deploy-done|custom <id> ...   # [WRITE → người thật thấy]
python ../auto-dev/tools/agent_init.py scan|draft|apply|check --project <P>   # chuẩn .agent/ cho repo sản phẩm (apply là [WRITE])
python feedback.py add|recall|list|search|stats --project <P> ...   # sổ học từ can thiệp người (recall bơm bài học cũ vào prompt run sau)
```

### mr-review (`.claude/skills/mr-review/tools/`) — xem `mr-review/SKILL.md`
```
python review_queue.py add --project etask --iid 123 | add-text "<tin có link MR>" | list --brief | next | pending
python review_ws.py prepare <job> [--with-merge] | diff <job> [--path P] | check-stale <job> | cleanup <job> | gc
python review_post.py validate|render|request-approval <job>    # agent dừng ở đây
python review_post.py approve|reject <job>                      # CHỈ người (cần TTY), duyệt gắn với đúng nội dung
python review_rules.py check <job>                              # luật tự đăng (REVIEW_AUTO_POST=off|shadow|auto)
python review_flow.py enqueue --project P --iid N | enqueue-text "<tin>" --source fchat | work [--once] | reconcile | status   # review BỀN: hết quota → dừng/chạy tiếp, MR đổi commit → review lại
python review_post.py sweep                                     # [WRITE] đăng review đã duyệt + báo FChat
```
Orca: automation "Auto review MR" = công tắc (precheck `review_queue.py pending`); listener FChat
(`tchat-automation/tools/group_watch.py`) chỉ xếp hàng + kích hoạt. `orca_adapter.py` (dev-automation)
là nơi DUY NHẤT gọi `orca` CLI. Router model/tài khoản: `agent_runner.py --role <r>` theo `work/agents.json`.
Task nhiều repo: `auto-dev/cookbook/multi-repo.md`.

### atask-automation (`.claude/skills/atask-automation/tools/`)
```
python tasks.py get|query|subtasks|by-sprint ...   # đọc
python tasks.py get-detail <id>                    # REST trực tiếp /api/tasks/{id} — đủ field hơn kênh ai/execute (cần ATASK_BEARER_TOKEN)
python tasks.py create|update|complete|move|assign-sprint|delete ...   # [WRITE]
python projects.py my-projects|my-lists|sprints|get-sprint|workspace ...
python search.py my-tasks|tasks|dashboard|candidates ...   # --status-type · --format summary|table|json · --fields ...
python analytics.py stats|by-status|by-priority|overdue|trends|finish-rates|unassigned|history ...
python analytics.py my-dashboard|org-dashboard|user-dashboard|project-dashboard|workload|by-metric|recent ...
python governed_search.py search --entity task --filter "field:op:value" ...   # DSL an toàn (whitelist)
python checklists.py list|create|delete|comments|add-comment|del-comment ...   # write có [WRITE]
```
Tất cả route qua `POST /api/ai/execute`, auth bằng header PAT. (52 tool server-side; map đầy đủ
trong `module/aiagent/tools/` của repo atask.)

## Cấu hình (.env)

| Khoá | Dùng cho |
|---|---|
| `AZURE_DEVOPS_ORG/PROJECT/PAT` | dev-automation |
| `GITLAB_URL/PRIVATE_TOKEN/PROJECT_ID` | dev-automation |
| `SSL_VERIFY` | dev-automation (true mặc định; false cho cert nội bộ) |
| `ATASK_BASE_URL/PAT_TOKEN/PAT_HEADER/VERIFY_SSL` | atask-automation |

Khi tắt SSL verify → cảnh báo người dùng.

## Guardrail (BẮT BUỘC)

1. **Hỏi xác nhận trước thao tác `[WRITE]`** lần đầu trong một mạch tự động: tạo branch/MR, đổi state, **mọi `notifier.py`** (người thật sẽ thấy).
   Ngoại lệ duy nhất: comment review MR do `review_post.py sweep` tự đăng khi `REVIEW_AUTO_POST=auto` và
   review qua mọi luật của `mr-review/tools/review_rules.py` (agent vẫn không tự gọi `gitlab_api.py mr-comment`).
1b. **Mốc duyệt là gate thật, không phải trạng thái.** `run_log.py checkpoint ... --source agent` (mặc định)
   **không** đủ để `advance deliver` ở `mode=checkpoint` — cần `--source human|telegram`. Đường chuẩn:
   `tg_gate.py parse` tự ghi checkpoint kèm proof. Đừng tự khai `--source human` khi không có người duyệt thật.
2. **Luôn confirm** trước thao tác xoá (`delete`, `del-comment`, `delete-branch`) và trước khi chuyển task sang trạng thái cuối (Done/Closed/Cancelled).
3. **Không hardcode token/URL** — luôn qua `config.py`.
4. Đọc cookbook liên quan trước khi chạy một workflow nhiều bước.

## Quy ước

- Branch: `<type>/<task_id>-<short-kebab-desc>` (vd `bugfix/12345-fix-null-pointer`).
- MR title: `<Type>: <Task Title>` (vd `Fix: NullPointerException in UserService`).
- Code Java/Spring Boot: theo `dev-automation/cookbook/java-standards.md`.

## Nền tảng (cross-platform: Windows · macOS · Ubuntu)

Toolkit chạy trên cả 3 OS. Kiểm tra mức sẵn sàng của máy:
```
python dev-automation/tools/doctor.py        # (hoặc python3) — báo OS, Python, CLI có/thiếu, feature nào chạy được
python agentkit.py security_scan scan --repo work/gitlab/idaas/etask [--history] [--format md --out F] | baseline | endpoints --public|--ids   # KIỂM BẢO MẬT offline theo security-audit/cookbook/standard.md (secret luôn che; exit 1 = lỗi MỚI, 3 = quét chưa đủ)
python agentkit.py machine_context [--json]  # bối cảnh máy ngoài git: .env theo nhóm, work/*.json, ~/.ssh, kubeconfig/Lens, DBeaver, gh, tài khoản agent — chỉ kiểm tồn tại, không đọc giá trị bí mật
python agentkit.py secret_sync status|push|pull <host> [--only P,..] [--force] [--yes]   # đồng bộ .env + work/{projects,platforms,agents,hosts,team}.json + work/kube|memory|secrets sang toolkit máy khác QUA SSH (host + toolkit_dir trong work/hosts.json); so 3 chiều theo hash, phía nhận backup, không xoá
```

- **Python**: `python` (Windows) · `python3` (macOS/Linux). Tool chỉ dùng **stdlib**, không pip.
- **UTF-8**: mọi tool tự ép stdout về UTF-8 (qua `config.py` / `probe_common.py`) → in tên/nội dung
  tiếng Việt không crash trên console Windows cp1252. Phòng hờ có thể đặt env `PYTHONUTF8=1`.
- **Đường dẫn**: dùng `os.path` (không hardcode `/` hay `\`); registry/`clone_dir` là dữ liệu máy-cụ-thể.
- **Tool thuần stdlib (urllib/socket) → chạy mọi OS, chỉ cần token**: azure/gitlab/notifier, atask,
  `probe_api/redis/kafka`, `probe_db` (mysql+postgres qua socket — `mysql_client.py`/`postgres_client.py`,
  KHÔNG cần psql/mysql CLI), `jenkins`, `kafka_ui`, `flow_check`, `local_app` (start/wait-health/stop
  app local cho e2e), `run_log`, `postman_gen`.
- **Tool wrap CLI ngoài (cần cài trên máy)**: `test_runner` (mvn/gradle/npm/go/pytest theo project),
  `local_app` chạy lệnh app (vd mvn spring-boot:run), bước commit/push (git). `doctor.py` cho biết cái nào thiếu.
- `fork_terminal.py`: Windows (`cmd /k`), macOS (`osascript`/AppleScript), Linux (gnome-terminal/
  x-terminal-emulator/xterm — tự dò).
- Môi trường phát triển chính: Windows + PowerShell; đã thiết kế để dev/CI trên macOS/Ubuntu chạy như nhau.
