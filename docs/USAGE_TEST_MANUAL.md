# 使用与测试手册 · Scene Agent / LLM 调度 / UE5 / ZEUS

> 适用版本：`dji_ue5_3dgs` @ `ad1467e`（2026-11-22），手册整理于 2026-11-25。
> 读者：黄明辉本人、接手 Agent、以及按学长口径验收的人。
> 本手册只回答两件事：**怎么用**、**怎么证明它真的跑通了**。
> 设计细节仍以各组件的 `README` 与冻结规格为准；本手册不复制设计，只给操作、判据和证据路径。

---

## 0. 先看这里：我要做什么？

| 我要…… | 去第几节 | 一条命令/入口 |
|---|---|---|
| 把 Scene Agent 跑起来，看 12 个接口 | §2 | `python -m scene_agent.server --root ./scene_agent_data --port 8770` |
| 一条命令跑完导入→编辑→回滚→undo→检查点 | §2.4 | `python scene_agent/examples/smoke_flow.py ...` |
| 证明 LLM 调度链路没坏 | §3 | `python -m unittest discover -s tests -v` + 黑盒验收 |
| 证明 UE5 能按 mission 出图且校验通过 | §4 | `run_mission.ps1` + `validate_output.py` |
| 证明 ZEUS L4→L5 小样可复现 | §5 | `make_l5_spec.py --demo` |
| 按学长要求交一阶段证据 | §7 | 对照表 + 录屏 SOP |

**学长验收口径（必须遵守）**：每阶段贴**实际输入、版本、文件、回读检查、完整录像、失败/未知和下一步**；不能用“装好了”“页面能打开”替代端到端与数值有效性。

---

## 1. 版本、环境与硬约束

### 1.1 本次手册配套验证（2026-11-25 实跑）

| 项 | 命令 | 结果 | 证据 |
|---|---|---|---|
| Scene Agent 单测 | `python -m unittest discover -s scene_agent/tests -v` | **22 tests OK**（3.56 s） | 终端输出 |
| Scene Agent 端到端 | `smoke_flow.py` | **15/15 PASS**，v0000→v0004 | [scene_agent/results/](../scene_agent/results/) 下 `scene_smoke_*.json` |
| Phase-1 单测 | `cd llm_drone; python -m unittest discover -s tests -v` | **118 tests OK**（13.79 s） | 终端输出 |
| 黑盒验收 | `python logs/lead/verify_acceptance.py --port 8766` | **27/27 PASS** | `llm_drone/logs/lead/acceptance_20261125_111918.json/.md` |
| UE5 4×4 渲染 | 见 §4 | 未在 11-25 重跑；沿用 11-22 证据 | `llm_drone/ue5_mission/results/validation_4x4_20261122.json`（ok=true） |
| ZEUS L4→L5 | 见 §5 | 未在 11-25 重跑；沿用 11-22 小样 | `tools/zeus_l5/README.md` 与 180k PLY |

> 未重跑的项必须在汇报里写“沿用某日证据”，不能写成今天已验证。

### 1.2 环境

- Windows 11；Python 3.12+（本项目实测 3.14.6）。
- `scene_agent`、`llm_drone/{orchestrator,sim,safety,tests}` **只用标准库**，不装依赖。
- UE5 只给 §4 用：UE 5.8.4 + `C:\UEW` ASCII junction + GPU 独占串行。
- 3DGS 训练只走 `pipeline/.venv`；本手册不要求装新包。

### 1.3 端口与工作目录（别串台）

| 服务 | 默认端口 | 启动目录 | 说明 |
|---|---|---|---|
| Scene Agent | 8765（**建议改 8770**） | `dji_ue5_3dgs` | 与仿真 Agent 默认端口冲突 |
| 仿真 Drone Agent | 8765 | `dji_ue5_3dgs/llm_drone` | `python -m sim.server` |
| 黑盒验收 | 8766 | 任意 | 自动起停 server |
| UE5 渲染 | 无网络端口 | `C:\UEW\dji_ue5_3dgs` | GPU 独占 |

**硬约束**：不改 `spec/PROTOCOL.md`、`tools.json`、`sample_mission.json`、PLY 62 字段、安全阈值；证据目录（`demo/runs`、`_verify`、`report/flight_raw`）只增不改；不伪造“已训练/已真机”。

---

## 2. Scene Agent：独立 HTTP 服务 + 整数版本链

对应学长 11-16 拍板 D6：独立 Python HTTP 服务、`v0000` 基线、单写者乐观锁、`manifest_sha256` 回读、undo/rollback。

### 2.1 启动与健康检查

```powershell
cd dji_ue5_3dgs
python -m scene_agent.server --root ./scene_agent_data --port 8770
# 另开终端：
Invoke-RestMethod http://127.0.0.1:8770/v1/scene/health
```

期望：`{"ok":true,"service":"scene-agent","version":"0.1"}`。服务只绑 `127.0.0.1`、单用户、无鉴权，**不要暴露到局域网**。

### 2.2 数据落盘布局

```text
<root>/scenes/<scene_id>/
  manifest.json                  # current_version、versions[]、world、provenance
  v0000/scene.json               # 规范化对象图（不含 version 字段）
  v0000/assets_inventory.json
  v0000/diff_from_parent.json    # v0 为 null
  v0001/...                      # 每次 commit/rollback/undo/checkpoint open 都 +1
  audit/scene_audit_<run_id>.jsonl
  checkpoints/cp_*.json
```

- `scene.json` 不含版本号，所以“回滚后 hash 与目标版本逐字节相等”可验证。
- manifest 在回读通过后才原子替换；失败留下的版本目录会被 `versions` 标成 orphan。

### 2.3 路由速查（12 个业务路由，POST + JSON；另有 health）

| 路由 | 读/写 | confirm | run_id | 关键返回 |
|---|---|---|---|---|
| `/v1/scene/import` | 写（一次性） | 不需要 | **必须** | `scene_version=0`、`manifest_sha256`、`readback` |
| `/v1/scene/load` | 读 | — | — | 当前/指定版本、`license_status`、`readonly` |
| `/v1/scene/query` | 读 | — | — | `n_total`、`cursor`、`elements[]` |
| `/v1/scene/get` | 读 | — | — | 单元素 + `derived.bounds_world_cm/wgs84_center` |
| `/v1/scene/edit/plan` | 不写盘 | — | 不需要 | `intent_id`、`requires_confirm`、`intent.scene_ref`、`preview_diff` |
| `/v1/scene/edit/commit` | 写 | **true** | **必须** | `new_version`、`scene_json_sha256`、`readback` |
| `/v1/scene/verify` | 读 | — | — | L1–L4 `checks` + `assertions` |
| `/v1/scene/versions` | 读 | — | — | `chain_integrity`、`gaps`、`orphans` |
| `/v1/scene/rollback` | 写 | **true** | **必须** | 新版本、`sha256_equals_target` |
| `/v1/scene/undo` | 写 | **true** | **必须** | 新版本、`sha256_equals_target` |
| `/v1/scene/checkpoint/save` | 写 | 不需要 | **必须** | `checkpoint_id` |
| `/v1/scene/checkpoint/open` | 写 | **true** | **必须** | 新版本、`sha256_equals_checkpoint` |
| `GET /v1/scene/health` | 读 | — | — | 存活探针 |

**返回约定**：业务失败仍是 **HTTP 200** + `{"ok":false,"error":{"code":"E_SCENE_*"}}`；只有协议/路径错误才 400/404/500。

### 2.4 一键端到端（推荐，验收用这条）

```powershell
# 终端 A
cd dji_ue5_3dgs
python -m scene_agent.server --root ./scene_agent_data --port 8770

# 终端 B（同一目录）
python scene_agent/examples/smoke_flow.py --base-url http://127.0.0.1:8770 --root ./scene_agent_data --out scene_agent/results
```

脚本会按顺序跑 15 步并写一份证据 JSON：

```text
import_v0000 -> load_v0 -> query_buildings -> get_bldg_003
-> plan_move_east_5m -> commit_v1 -> verify_v1 -> versions_v1
-> get_bldg_003_after -> rollback_to_v0 -> undo_rollback -> verify_v3
-> checkpoint_save -> checkpoint_open -> verify_v4
```

判据（全满足才算过）：

1. 15 行全部 `PASS`；
2. 末行 `versions=0..4  ok=True`；
3. 证据 JSON 里 `verdicts.rollback_sha_equals=true`、`undo_sha_equals=true`；
4. `files[]` 至少包含 `manifest.json`、`v0000..v0004/scene.json`、`audit/*.jsonl`、`checkpoints/cp_*.json`（本次 18 个文件）。

本次实测输出（节选）：

```text
PASS import_v0000
...
PASS verify_v4

scene_id=smoke_20261125_111906_0f22  versions=0..4  ok=True
evidence: scene_agent\results\scene_smoke_20261125_111906_0f22.json
```

### 2.5 手工逐步调用（排障用）

PowerShell 下用 UTF-8 字节提交，避免中文乱码：

```powershell
$base = 'http://127.0.0.1:8770'

# 1) 导入 v0000（示例场景，改一个独立 scene_id 便于重复跑）
$raw = Get-Content 'scene_agent/examples/scene_import_demo.json' -Raw
$raw = $raw.Replace('"campus_demo"', '"manual_demo"')
$raw = $raw.Replace('20261122_1800_demo', 'manual_import_1').Replace('c-import-1', 'manual_import_1')
$imp = Invoke-RestMethod -Uri "$base/v1/scene/import" -Method Post -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($raw))
"v=$($imp.scene_version) sha=$($imp.manifest_sha256.Substring(0,12)) readback=$($imp.readback)"

# 2) 自然语言 dry-run（只预览，不写盘）
$planBody = @{ scene_id = 'manual_demo'; utterance = '把3号楼往东移5米' } | ConvertTo-Json
$plan = Invoke-RestMethod -Uri "$base/v1/scene/edit/plan" -Method Post -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($planBody))
"intent=$($plan.intent_id) confirm=$($plan.requires_confirm) modified=$($plan.preview_diff.summary.modified)"

# 3) 确认提交 v0001
$commitBody = @{
  scene_ref = $plan.intent.scene_ref
  intent_id = $plan.intent_id
  expected_version = 0
  confirm = $true
  run_id = 'manual_run_1'
  command_id = 'manual_c1'
} | ConvertTo-Json -Depth 8
$commit = Invoke-RestMethod -Uri "$base/v1/scene/edit/commit" -Method Post -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($commitBody))
"v=$($commit.previous_version)->$($commit.new_version) readback=$($commit.readback)"

# 4) 回读校验
$verify = Invoke-RestMethod -Uri "$base/v1/scene/verify" -Method Post -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes((@{ scene_id='manual_demo'; scene_version=1 } | ConvertTo-Json)))
"readback=$($verify.readback) checks=$($verify.checks.Count)"
```

注意：`scene_ref` 来自 plan 的 `intent.scene_ref`；`expected_version` 必须等于当前版本，否则 `E_SCENE_VERSION_CONFLICT`。重复导入要同时换 `scene_id`、`run_id`、`command_id`，否则会命中幂等缓存或 `E_SCENE_ALREADY_EXISTS`。

### 2.6 回读 L1–L4 到底查什么

| 级别 | 检查 | 典型失败码 |
|---|---|---|
| L1 | `scene.json` / `assets_inventory.json` / `diff_from_parent.json` 三个文件都在 | `E_SCENE_READBACK_MISSING` |
| L2 | scene schema、对象图 schema、frame 一致、object_id 唯一 | `E_SCENE_READBACK_SCHEMA` |
| L3 | diff 里的 add/remove/modify 与结果一致、锚点误差 ≤ 50 cm | `E_SCENE_READBACK_INVARIANT` |
| L4 | `scene.json` sha256 与 manifest 记录一致、资产 sha256 可回读 | `E_SCENE_READBACK_HASH_MISMATCH` |

`verify` 的 `assertions` 还额外给 `elements_conserved` / `hash_match` / `frame_consistent` 三个布尔值。

### 2.7 负向测试（必须能拒绝）

| 场景 | 触发方式 | 期望 |
|---|---|---|
| 没带确认 | commit/rollback/undo 不带 `confirm` | `E_CONFIRM_REQUIRED`（HTTP 200） |
| 版本过期 | `expected_version` 不等于当前版本 | `E_SCENE_VERSION_CONFLICT` |
| 许可证未声明 | import 时 license 字段缺失或“待确认”，再 commit | `E_SCENE_LICENSE_UNDECLARED` |
| splat 只读 | 对 `geometry.kind=splat` 的元素 translate/rotate/scale | `E_SCENE_ASSET_NOT_EDITABLE` |
| 锁定对象 | 元素 `locked=true` 后提交修改 | `E_SCENE_OBJECT_LOCKED` |
| 缺 run_id | 写操作不带 run_id | `E_SCENE_RUN_ID_REQUIRED` |
| 名称歧义 | 同名对象按 name 修改 | `E_SCENE_AMBIGUOUS_TARGET` |
| 越界 | 平移/缩放超出 `bounds_cm` 或 500 m | `E_SCENE_BOUNDS_VIOLATION` / `E_SCENE_PARAM_RANGE` |

这些用例在 `scene_agent/tests/test_store.py` 与 `test_http.py` 中有对应断言；改代码后必须全绿。

### 2.8 22 个单测覆盖了什么

```powershell
cd dji_ue5_3dgs
python -m unittest discover -s scene_agent/tests -v
```

覆盖：导入/加载、plan/commit、L1–L4、版本冲突、confirm、许可证、splat 只读、锁定、no-op、run_id、rollback/undo 的 hash 相等、checkpoint、幂等 command_id、orphan、HTTP 流程、HTTP 业务错误仍 200、未知路径 404。

### 2.9 已知边界（PoC，不要过度声称）

1. **没有 UE5 联动**：`scene.json` 只是对象图，尚未在编辑器里加载。
2. intent 只存内存，TTL 300 s；服务重启即失效。
3. 资产只登记清单，没有上传/替换接口。
4. 自然语言解析只支持“把 X 往东/南/西/北/上/下移 N 米”和“把 X 旋转 N 度”；真实 LLM 路径应直接产出 `ops`。
5. 不支持分支/合并；单用户、无鉴权、只绑回环。
6. `E_SCENE_RUN_ID_REQUIRED`、`E_SCENE_ALREADY_EXISTS` 是 PoC 补充码。

---

## 3. Phase-1：LLM 调度仿真闭环

### 3.1 单测（最快回归）

```powershell
cd dji_ue5_3dgs/llm_drone
python -m unittest discover -s tests -v
```

判据：末行 `Ran 118 tests ... OK`（本次 13.79 s）。这是“代码没坏”，**不能单独当验收**。

### 3.2 黑盒验收 27/27（学长最认这个）

```powershell
cd dji_ue5_3dgs/llm_drone
python logs/lead/verify_acceptance.py --port 8766
```

- 脚本**不 import** 被测代码，只走 HTTP，自己起停仿真 Agent，避免“自己测自己”。
- 判据：末行 `=== ACCEPTANCE 27/27 passed ===`。
- 证据：`llm_drone/logs/lead/acceptance_<ts>.json/.md`（本次 `acceptance_20261125_111918`）。
- 覆盖：A1–A10（限高、围栏、禁飞、低电量、无确认、GPS、链路、参数、real 模式）+ 审计可解析、事件类型齐备。

### 3.3 确定性演示（不需要 LLM）

```powershell
# 终端 A
cd dji_ue5_3dgs/llm_drone
python -m sim.server --port 8765 --time-scale 20

# 终端 B（同目录）
python -m orchestrator.run_demo --agent-url http://127.0.0.1:8765 --scenario P1 --scripted-for P1 --out demo/runs
```

判据：控制台出现 `PASS n_photos=... rejected=0 codes=[]`；证据在 `demo/runs/<run_id>/`（transcript、审计、mission、photos、metrics）。

### 3.4 真实 LLM（可选，不列入每日回归）

需要本机 Ollama + `qwen3.5:4b`，且请求必须显式 `options={num_ctx:16384,num_predict:1024,temperature:0.1}`；默认 4096 会截断多轮工具结果，产生空响应。

```powershell
python -m orchestrator.run_demo --agent-url http://127.0.0.1:8765 --scenario all --out demo/runs
```

### 3.5 交付前检查

1. 单测 118 OK；
2. 黑盒 27/27；
3. 至少一条确定性 P1 run 的十件套齐全；
4. 失败/拒绝都有审计 JSONL，且错误码逐字符合 `spec §8.2`；
5. 不把 historical 证据改写成今天的结果。

---

## 4. UE5：Mission JSON → 航拍 PNG + 真值 metadata

### 4.1 前置条件（不满足就别启动）

- 已建 ASCII junction：`C:\UEW` → 仓库根；启动目录必须是 `C:\UEW\dji_ue5_3dgs`。
- UE 5.8.4 已安装；**没有其他 UnrealEditor 进程**；GPU 独占，串行。
- CPU 温度 < 80 °C；`run_mission.ps1` 有温度预检，**不要用 -Force 绕过**。
- 预计 UE 进程 40–90 s（冷启动更久），脚本内每帧约 0.23–0.30 s。

### 4.2 离线干跑（不占 GPU）

```powershell
cd C:\UEW\dji_ue5_3dgs
python ./llm_drone/ue5_mission/mission_io.py --mission ./llm_drone/spec/sample_mission.json --out ./llm_drone/ue5_mission/results
powershell -ExecutionPolicy Bypass -File ./llm_drone/ue5_mission/run_mission.ps1 -DryRun
```

判据：生成 `results/mission_plan.json`；`-DryRun` 打印命令行且不启动 UE。

### 4.3 正式渲染（4×4 园区航线）

```powershell
powershell -ExecutionPolicy Bypass -File ./llm_drone/ue5_mission/run_mission.ps1 -Mission llm_drone/spec/sample_mission.json -Out data/synthetic/mission_4x4_repro -Exposure 0.6 -Sun 22
```

输出：`images/0001..0016.png`（1600×1200）、`metadata.json`、`poses_mission.json`、运行摘要。
**不要写到 `mission_4x4_20261122`**：那是 11-22 的证据，只增不改。

### 4.4 离线验收校验

```powershell
python ./llm_drone/ue5_mission/validate_output.py --out data/synthetic/mission_4x4_repro --mission llm_drone/spec/sample_mission.json --results llm_drone/ue5_mission/results --tag 4x4_repro
```

判据：`results/validation_4x4_repro.json` 中 `ok=true`。与 11-22 已入库证据 `results/validation_4x4_20261122.json` 对照：同为 16 PASS / 0 FAIL / 1 SKIP / 4 WARN；4 条 WARN 都是 −45° 前视相机落点超出足迹、仍在 400 m 地面内的正常几何现象。人工目视看对应的 `contact_sheet_*.png`。

### 4.5 已知限制

1. 场景是程序化园区（805 actors，90 m × 90 m），不是东京真实街区。
2. `origin_wgs84` 必须等于 39.9042/116.4074/43；东京坐标会被拒绝（**11-22 已按学长要求保留冻结校验**）。
3. 分辨率/内参固定 1600×1200、fx=fy=1148.3429，mission 里不同相机参数会被拒绝。
4. 单帧光栅，无 TAA/畸变；画面偏亮是已知风格。

---

## 5. ZEUS L4→L5：180k 高斯最小链路

```powershell
cd dji_ue5_3dgs
python tools/zeus_l5/zeus_frame.py --selftest
python tools/zeus_l5/make_l5_spec.py --demo --count 180000 --out <tmp>/zeus_l5_demo
```

判据：

- `selftest OK`；`kx≈90440.8 m/deg`；`terrain center height = 10.000 m`。
- stdout JSON：`buildings=12`、`gaussians=180000`、`ply_bytes=44641531`、`unit="m"`、`flags.trained_radiance_field=false`。
- 输出目录：`gaussians.ply`（44.6 MB，**不入库**）、`l5_scene.json`（含 `gaussians.sha256`）、`l4_block.json`。

**边界**：只“摆放”高斯，不训练、不评测；PSNR/SSIM 保持 null；正射取色未实现；真实 `--bld` 输入不在仓库。不要把它说成“已完成 3DGS 重建”。

---

## 6. 3DGS 流水线（只读检查 + 训练入口）

只读验证数据集能被流水线加载：

```powershell
cd dji_ue5_3dgs
pipeline\.venv\Scripts\python.exe pipeline\dataset.py --data data/synthetic/mission --scale 0.5
```

最小训练（示例数据，不需 UE）：

```powershell
pipeline\.venv\Scripts\python.exe pipeline\03_train_3dgs.py --data data/samples/synthetic_campus_v1 --out data/trained/sample_campus/run1 --iters 1500 --res-scale 0.5 --backend puretorch
pipeline\.venv\Scripts\python.exe pipeline\05_eval.py --run data/trained/sample_campus/run1 --val data/samples/synthetic_campus_v1 --res-scale 0.5
```

判据与完整结果见 [pipeline/RESULTS.md](../pipeline/RESULTS.md)、[RESULTS.md](RESULTS.md)。**训练前必须确认数据来源许可与单位**，不要把演示 PSNR 当生产精度。

---

## 7. 按学长要求交证据

### 7.1 对照表（每阶段照这个填）

| 学长要求 | 本手册章节 | 产物/证据 | 合格判定 |
|---|---|---|---|
| 实际输入 | §2.4 / §3.3 / §4.3 | 导入 JSON、utterance、mission JSON、run_id | 原始输入可复制，不是截图口述 |
| 版本 | §2.3 / §2.4 | `scene_version`、`manifest_sha256`、`current_version` | 每次写操作版本 +1，链完整 |
| 文件 | §2.2 / §2.4 | 版本目录、`files[]`、PLY/PNG 路径 | 文件真实存在且大小合理 |
| 回读检查 | §2.6 / §4.4 | L1–L4、`validation_*.json` | 全部 pass / `ok=true` |
| 完整录像 | §7.2 | 屏幕录制文件（放 `_shots/`） | 从输入到回读一条不断，含失败用例 |
| 失败/未知 | §8 | 错误码、已知限制、卡点 | 不隐藏，写清影响与下一步 |
| 下一步 | §8 | 带优先级和触发条件 | 不是“继续优化”这类空话 |

### 7.2 录屏 SOP（3–5 分钟，一次录完）

1. 0:00–0:20 环境与版本：`git rev-parse --short HEAD`、Python 版本、端口。
2. 0:20–0:50 Scene Agent 启动 + health。
3. 0:50–2:30 跑 `smoke_flow.py`：15 行 PASS、版本号、证据 JSON 路径；打开 JSON 展示 `verdicts` 和 `files`。
4. 2:30–3:10 故意失败一次：不带 `confirm` 提交 → 展示 `E_CONFIRM_REQUIRED`；再用旧 `expected_version` → `E_SCENE_VERSION_CONFLICT`。
5. 3:10–4:00 打开版本目录，展示 `scene.json` 与 `diff_from_parent.json`，指出 rollback 后 sha 相等。
6. 4:00–4:30（可选）UE5 校验 JSON 或 `acceptance_*.md`。

存放：`_shots/` 或 `_verify/`（**只增不改**），文件名带日期与场景；不要把录屏放进 git。

### 7.3 这些说法不合格

- “服务起来了”“页面能打开”——没有端到端输入输出。
- 只贴单测 OK——没有黑盒验收/回读。
- 只给截图——没有版本号、sha256、文件路径。
- 把 11-22 的证据写成 11-25 新跑——时间与命令必须对得上。
- 声称“3DGS 已训练/已真机”——当前 `trained_radiance_field=false`、MSDK 桥未编译未飞。

---

## 8. 失败、未知与下一步（截至 2026-11-25）

| 项 | 状态 | 影响 | 下一步 |
|---|---|---|---|
| ZEUS 三维成品数据不在 git | **阻塞** | 东京真实街区无法接入 UE5 | 已向学长要位置；先用 L4 先验与园区原点 |
| UE5 渲染器 origin 硬绑定 | 已知限制 | 东京坐标 0 帧 | 学长拍板：本期保留冻结校验，不参数化 |
| 4090 入口未开通 | 待学长 | 无法做高精度 3DGS 迭代 | 回信附 SSH 公钥 + 200 GB/24 GB 需求 |
| Scene Agent 无 UE5 联动 | PoC 边界 | 只能在 HTTP 层演示 | 下一阶段把 `scene.json` 加载进编辑器 |
| Scene Agent 无鉴权 | PoC 边界 | 只能本机单用户 | 接盖亚工作台时补鉴权与多用户 |
| MSDK v5 桥未编译/未真机 | 设计层 | 不能声称已飞 | Phase-2 再排 |
| 3DGS 演示 PSNR 16.62 dB | 演示级 | 不代表生产精度 | 4090 到位后重训并补指标 |
| 真实 LLM 依赖 4B 模型 | 可选路径 | 无 Ollama 时只能 scripted | 默认回归用 scripted + 黑盒验收 |

---

## 9. 每日/每周回归清单

**改完代码（约 3 分钟）**

```powershell
cd dji_ue5_3dgs
python -m unittest discover -s scene_agent/tests -v
cd llm_drone
python -m unittest discover -s tests -v
python logs/lead/verify_acceptance.py --port 8766
```

期望：22 OK / 118 OK / 27/27。

**交付前（约 10 分钟 + 录屏）**

1. §2.4 smoke 15/15；
2. §4.4 UE5 校验 `ok=true`（如果本次动了渲染相关代码）；
3. §7 对照表逐项填；
4. 证据路径写进当周 #236 跟帖；
5. 微信给学长打招呼并附 #236 链接。

---

## 10. 错误码速查（Scene Agent）

| 错误码 | 含义 | 处理 |
|---|---|---|
| `E_SCENE_NOT_FOUND` | 场景不存在 | 先 import |
| `E_SCENE_ALREADY_EXISTS` | 场景已存在（import 一次性） | 换 scene_id 或删数据根 |
| `E_SCENE_VERSION_CONFLICT` | `expected_version` 过期 | 重新 load/plan |
| `E_SCENE_VERSION_HASH_MISMATCH` | `manifest_sha256` 对不上 | 重新 load 取最新 hash |
| `E_SCENE_INTENT_EXPIRED` | plan 超过 300 s 或场景已变 | 重新 plan |
| `E_SCENE_LICENSE_UNDECLARED` | 许可证未声明，只读 | 补 license 后重新 import |
| `E_SCENE_ASSET_NOT_EDITABLE` | splat 只读 | 只改名/属性，不改几何 |
| `E_SCENE_OBJECT_LOCKED` | 对象锁定 | 先解锁（当前 PoC 无接口，需换元素） |
| `E_SCENE_PARAM_TYPE` / `E_SCENE_PARAM_RANGE` | 参数类型/范围错 | 按提示修正 |
| `E_SCENE_BOUNDS_VIOLATION` | 超出场景边界 | 缩小位移或扩 bounds |
| `E_SCENE_READBACK_*` | 回读失败 | **停写**，查版本目录与 manifest |
| `E_CONFIRM_REQUIRED` | 写操作没带 `confirm=true` | 补确认并复述 |

完整定义见 [scene_agent/errors.py](../scene_agent/errors.py)。

---

## 附：命令索引

| 目的 | 命令 |
|---|---|
| Scene Agent 启动 | `python -m scene_agent.server --root ./scene_agent_data --port 8770` |
| Scene Agent 端到端 | `python scene_agent/examples/smoke_flow.py --base-url http://127.0.0.1:8770 --root ./scene_agent_data --out scene_agent/results` |
| Scene Agent 单测 | `python -m unittest discover -s scene_agent/tests -v` |
| Phase-1 单测 | `cd llm_drone; python -m unittest discover -s tests -v` |
| 黑盒验收 | `python logs/lead/verify_acceptance.py --port 8766` |
| 确定性 P1 | `python -m orchestrator.run_demo --agent-url http://127.0.0.1:8765 --scenario P1 --scripted-for P1 --out demo/runs` |
| UE5 干跑 | `python llm_drone/ue5_mission/mission_io.py --mission llm_drone/spec/sample_mission.json --out llm_drone/ue5_mission/results` |
| UE5 渲染 | `powershell -File llm_drone/ue5_mission/run_mission.ps1 -Mission ... -Out ...` |
| UE5 校验 | `python llm_drone/ue5_mission/validate_output.py --out ...` |
| ZEUS 自检 | `python tools/zeus_l5/zeus_frame.py --selftest` |
| ZEUS 小样 | `python tools/zeus_l5/make_l5_spec.py --demo --count 180000 --out <tmp>/zeus_l5_demo` |
