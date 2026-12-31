---
name: faculty-lite
description: 使用 Faculty Lite 2.0 采集高校学者公开信息、提取并核验原文证据、按词表进行学科方向分类（支持标准双盲复核与单会话快速初判模式），并导出带审计门禁的 XLSX/CSV 交付件。
---

# Faculty Lite 2.0 操作手册

当用户说“采集某大学/学院教师信息”“继续上次学校”“补查邮箱或学科方向”“复核学科方向”“导出表格”“用快速模式先跑一版”时，由 AI 宿主直接编排执行，无需用户手动写 JSON 或敲命令。只有学校名、采集范围、模式偏好或授权边界无法确定时才向用户提问。

开始前请先：
1. 运行 `python doctor.py` 确认 Python 3.10+、`openpyxl`、规则文件与词表就绪（缺 `openpyxl` 时先安装 `python -m pip install -r requirements.txt`）。
2. 完整阅读 [海外高校学者信息采集与交付通用规则.md](海外高校学者信息采集与交付通用规则.md)（业务规则 v1.9.2，工具版本 2.0；V2 展示依据为 `标签｜等级｜短理由`，完整证据留存于本地 `cards.json`）。
3. 确定工作目录：默认放在仓库下已被 `.gitignore` 忽略的 `./runs/<学校英文简写>/snap`（快照工作区，下称 `SNAP`）与 `./runs/<学校英文简写>/stage_01`（每次导出新建目录，下称 `STAGE`），或使用用户指定的绝对路径。**绝不把采集快照、名册、判定或导出文件加入 Git。**

字段格式最小合法样例见 [examples/roster.example.json](examples/roster.example.json)、[examples/decision.example.json](examples/decision.example.json) 与 [examples/plan.example.json](examples/plan.example.json)。

---

## 模式选择（三档模式）

| 维度 | 精准风险复核（默认标准模式） | 最严全量双盲（`--strict-review`） | 单会话快速模式（`--fast`，初判候选版） |
|---|---|---|---|
| 适用场景 | 绝大多数正式建库（兼顾高准确率与低成本） | 冻结评测、学术验收基线 | 单窗口快速试跑、全校摸底初筛 |
| 复核机制 | 高置信、独立无重叠且零语境/干扰风险的研究陈述可绿通；空白、中低置信、项目成果、摘录重叠及任何语境/干扰线索强制双盲 | 仅单方向无风险高置信绿通，所有多方向强制双盲 | 单判直出，**依然强制**原文回查、词表、独立贡献与语境说明硬门槛 |
| 筛选命令 | `python review.py SNAP --compact --needs-review` | `python review.py SNAP --compact --needs-review --strict-review` | 跳过 `review.json` |
| 导出命令 | `python deliver.py SNAP STAGE` | `python deliver.py SNAP STAGE --strict-review`（若已跑过 `--strict-review` 筛选则自动继承 `review_policy.json`） | `python deliver.py SNAP STAGE --fast` |
| 审计门禁 | `python work/scholar_audit.py ... --snapshot STAGE --gate` | `python work/scholar_audit.py ... --snapshot STAGE --gate --strict-review` | `python work/scholar_audit.py ... --snapshot STAGE --gate --allow-fast` |

---

## 一、采集与证据固化（`collect.py`）

1. **核验范围与入口**：确认目标学校与院系官方名录、分页规律、排除人群（如学生、行政、纯荣休按规则处理）。检查首、中、末段与易混页；只抓取核实过的公开网址，不把页面链接自动当爬取队列；遵守站点许可与限速（`--delay >= 1`）。
2. **抓取与模板提取**：

```bash
# 试探抓取目录页（查看 suggested_templates 与 pagination）
python collect.py URL --out SNAP

# 核实首中末条目后用固定模板离线重解析（不重复发网络请求）
python collect.py URL --out SNAP --offline --template ".person" "h2" ".role"

# 批量抓取详情页（每行一个 URL，支持 # 注释行，跨多域名可加 --workers 1..8）
python collect.py --list reviewed.txt --out SNAP --detail --template "article" "h1" ".job" --delay 1 --workers 4

# 动态 JS 渲染页面或人工浏览器另存的公开页：离线导入（完整保留哈希与证据链）
python collect.py URL --html rendered.html --fetched-at "2026-12-30T08:00:00+00:00" --out SNAP --detail --template "main" "h1" ".job" --body "#bio,#research"

# 公开 JSON / Schema.org Person 数据导入
python collect.py URL --html people.json --format json --out SNAP
```

3. **模板与提取要点**：
   - `--template BLOCK NAME TITLE` 支持标签、多类名、ID、属性选择器（含引号内空格/逗号）、子代 `>`、后代与逗号并集。没有独立容器时，可将已确认的姓名标题同时作为容器和姓名选择器，程序会自动截取到下一同级或更高标题。
   - 详情页（`--detail`）会自动将个人简介中含明确本人研究陈述的段落前置纳入 `passages` 并过滤 `View Publications` 等空链接提示，大幅减少后续复核额外翻读全文的轮次。
   - 邮箱提取自动支持 `mailto:`、Cloudflare `data-cfemail`、`data-u`/`data-d`（或 `data-user`/`data-domain` 明文/Base64 混淆）、纯文本、`[at]/[dot]` 及 `{user} @domain` / `[user] @domain` 括号包裹混淆地址，自动过滤静态资源文件名并排除无关标题区（如 `Colleagues`/`Team`/`Related`）；人员块内存在显式邮箱时优先采用显式邮箱。
   - 网络层自动处理 `gzip`/`deflate` 解压（上限 16 MB）与 BOM/`<meta charset>` 编码嗅探（`gb2312`/`gbk` 升级 `gb18030`，`iso-8859-1` 按 `cp1252`）；跨域名 `--workers N`（1–8）并发抓取时同域名仍严格串行限速。
   - 401/403 对从未成功过的主机或命中登录/验证页时立即停止同主机；已返回过 200 的主机仅封禁该失效 URL，连续达到 `--max-host-403`（默认 3）再熔断整站；429/503 记录等待时间；每地址每快照最多 3 次尝试；404 重试须显式加 `--retry-failed`。
   - **动态 JS 页与人工保存导入**：若公开页依赖前端 JS 渲染或对脚本弹人机验证，严禁脚本绕过；可使用无验证的正常浏览器渲染，或由用户本人在浏览器正常打开公开页另存为 HTML 后通过 `--html` 离线导入，或转查该校科研门户/ORCID 等其他公开渠道。
4. **检查 `SNAP/index.jsonl`**：确认无未闭合分页、未请求或异常状态（退出码 `1` 表示存在未闭合条目）。每个快照目录使用单一写入进程。

---

## 二、身份核对与冻结名册（`roster.json`）

1. **一键生成名册草稿**（避免手抄 64 位快照文件名和 `block` 索引）：

```bash
python review.py SNAP --init-roster --school "Example University"
```

2. 核对并修订生成的 `SNAP/roster.draft.json`，确认后另存为 `SNAP/roster.json`（冻结分母）：
   - 核查在职状态、本人归属、姓名展示顺序、稳定 ID、角色、邮箱及跨档案映射，**禁止仅凭姓名或邮箱自动合并**。
   - 每个来源通过 `file`、`block`、`match` 关联；首条给出名录与当前岗位，后续用于补查。单一来源仅当其以 `--detail` 采集时可作为 `home`（目录页禁止充当 `home`）。
   - 姓名比对自动剥离常见中英文称谓前缀与明确学位后缀（保留 `Jr.`/`Sr.` 及短姓）；原文写法与展示名存在语序或缩写差异时，在人员或来源上声明 `raw_name`。
   - 名录仅为泛称职称（如 `Faculty`/`Academic Staff`）或需核定职称时，可在人员上显式写 `title`（非空值须在本人证据中有原文依据；置空 `""` 时须在 `gaps["职称"]` 说明）。
   - 同名异人须填写 `distinct`；身份未核实者设置 `identity_pending` 并单列待查，不静默删除。

---

## 三、生成盲包、大校分片与学科方向判定（`review.py`）

### 3.1 生成紧凑句索引盲包（大校强烈建议按 30–40 人分片并行）

```bash
# 中小批次（≤ 50 人）
python review.py SNAP --compact

# 大校/全院批次（> 50 人）：同时在 SNAP/shards/ 生成每片 30 人的小包，供并行子代理分别处理
python review.py SNAP --compact --shard 30
# 自定义词表时统一附加 --vocab path/to/custom_labels.csv
```

`--compact` 会在 `SNAP/blind.json` 中为每人输出去重段落 `texts`、来源映射 `sources`、句索引数组 `spans`（`[source_idx, 原句]`）及干扰线索提示 `hints`。

### 3.2 提交初判（`SNAP/decision.json`）

- 若启用了分片并行：给每个独立子代理分配一个 `SNAP/shards/blind_XX.json`，产出对应的 `SNAP/shards/decision_XX.json`，全部完成后一键无覆盖合并：
  ```bash
  python review.py SNAP --merge-parts decision
  ```
- 每人结构为 `{token, author, items}`：
  - `token` 原样复制盲包中的版本指纹；`author` 填写真实判定来源（例如 `"antigravity-primary"`）。
  - `items` 最多 3 项，按主次排序，无充分证据用 `[]`。
  - 使用 `span`（单句索引）或 `spans`（同来源连续多句索引数组）简写时，程序自动回填 `source`、`quote`、`role`、`time`、`result`、`object`、`contribution` 及高/中置信度默认 `limit`，但 **`label`、`level`、`focus`、`kind`、`topic`、`reason` 必须显式给出**；低置信度须写明具体 `limit`；项目/成果须附 `details`（连续成果另附至少 2 件独立 `works` 且不得标为“高”）；命中语境风险时必须填写 `context` 说明排除的其他解释与剩余依据。
- **语义铁律**：
  - `focus` 取 `本人研究`、`工具`、`背景` 或 `待核`，只有 `本人研究` 可进入主表。
  - 先核当前主体与否定语境，严格区分学历、院系、授课、团队专长、会议名称与本人当前研究。
  - 第二、第三方向必须各自有独立研究贡献（不能是上下位换名、工具使用、应用场景或单篇偶然合作）。
  - 重点区分：应用算法 vs 算法创新（AI/ML 共存须核各自贡献）、材料加工 vs 艺术创作、实验设计 vs 设计学、游戏/品牌机制 vs 机械工程、数学教育 vs 数学理论、临床服务 vs 医学研究、普通软件使用 vs 网络安全、物流/规划应用 vs 交通工程。

### 3.3 复核编排（按所选模式执行）

#### A. 标准模式（默认精准风险复核 / 可选 `--strict-review`）

1. 筛出真正存在风险、需要独立双盲复核的人员（默认仅放行全高置信、`本人研究陈述`/`个人研究字段`、无摘录重叠且零语境/干扰线索的清晰记录；加 `--strict-review` 则强制所有多方向均进双盲；大校同样可加 `--shard 30` 并行盲审）：

```bash
python review.py SNAP --compact --needs-review --shard 30
```

2. 若输出数量 `> 0`，生成了 `SNAP/blind_review.json`（及分片）：
   - 在支持子代理的 AI 宿主中，启动**全新、无前文上下文的独立子代理**，只提供 `blind_review`、词表 `labels.csv` 与学科分类规则（**严禁传入 `SNAP/decision.json`**），由其独立输出 `review.json`（分片时输出 `SNAP/shards/review_XX.json` 再运行 `python review.py SNAP --merge-parts review`）。
   - 双盲双方对同一标签给出相同等级且均通过原文验真时，即使分别引用了不同来源（如目录页与详情页），系统自动按“双源互证”通过并优先展示详情页来源，无需无效裁决。
3. **分歧裁决（仅针对仍有分歧的记录）**：
   - 逐项标签/等级分歧：另建独立裁决文件 `SNAP/adjudication.json`，`token` 为 `review.fingerprint([packet, first, second])`，裁决者 `author` 须不同于初判和复核。双方均未发现的新增方向附 `discovery` 与 `discovery_token`。若独立裁决拒绝了某人全部候选方向，`deliver.py` 会自动将裁决拒绝理由写入《待核查清单》，无需回头修改 `roster.json`。
   - 排序分歧（或原主方向撤下/保留集合变化）：另建 `SNAP/order.json`，`token` 为 `review.fingerprint([first, second])`（有逐项裁决时为 `review.fingerprint([first, second, adjudication])`），重排全部通过项并写 `reason`。

#### B. 单会话快速模式（`--fast`，初判候选版）

当用户明确要求单人单窗口快速跑通或全校初筛时：
- 完成 `SNAP/decision.json` 后，跳过 `review.json`，直接进入第四步并在 `deliver.py` 附加 `--fast`。
- 系统仍会严格执行单判原文回查、词表、独立贡献、项目/成果降级和语境风险 `context` 检查，并在文件名、Excel 汇总表及 `label_reviews.json` 中诚实标注为“初判候选版”。

---

## 四、导出、门禁与验收（`deliver.py` & `work/scholar_audit.py`）

### 标准模式（默认）

```bash
python deliver.py SNAP STAGE
python work/scholar_audit.py STAGE/*_学者信息库_*.csv --snapshot STAGE --gate --details
python deliver.py SNAP STAGE --verify
```

### 单会话快速模式（初判候选版）

```bash
python deliver.py SNAP STAGE --fast
python work/scholar_audit.py STAGE/*_学者信息库_*.csv --snapshot STAGE --gate --allow-fast --details
python deliver.py SNAP STAGE --verify --fast
```

- 修订导出可加 `--previous OLD_STAGE`，并在 `roster.changes` 按人员键记 `[原因, 证据URL, 变更日期]` 或按字段细分 `{"字段名": [...], "*": [...]}`；可用 `roster.revision_tag` 和 `roster.version_suffix` 控制文件名。
- 退出码 `3` 表示存在未决项、岗位/单位依据混入、审计材料缺失（未传 `--snapshot` 或缺 `label_reviews.json`/`cards.json`）或快速模式项未获 `--allow-fast` 放行，须逐项处理后重验。
- `--verify` 会从原始快照重新验证主表 CSV、XLSX 全工作表（含公式与汇总值）、`cards.json` 与 `label_reviews.json` 的逐格一致性；修订版可加 `--previous OLD_STAGE` 同步重算并校验“本次变更”工作表。
- 正式交付前仍须完成通用规则第 13 节人工/语义抽查与统计核对，按第 14 节向用户汇报文件、范围、已核人数、缺口、受限及未决，并保存 `task_state.md`。

---

## 五、跨批复用、分级补查与量化评测

### 5.1 跨批验收结论复用

```bash
# 1. 由验收方在已通过独立验收的旧阶段目录登记复用指纹（自动排除快速模式、未决、空白、低置信度）
python review.py OLD_STAGE --approve

# 2. 在新快照目录筛选可复用人员并生成其余人的盲包
python review.py NEW_SNAP --compact --reuse OLD_STAGE

# 3. 将复用结论安全并入 NEW_SNAP/decision.json 等文件（禁止覆盖重名键）
python review.py NEW_SNAP --merge-reused
```

### 5.2 分级补查（`supplement.py`）

```bash
# 从冻结名册自动发现缺失学科方向人员的补查起点与候选链接（自动结合 SNAP/decision.json 或 --stage 识别空白/低置信/待核缺口）
python supplement.py SNAP SNAP/roster.json SNAP/roster_plan.json --roster
# 若已有阶段导出目录，可加 --stage STAGE 联合识别缺口
python supplement.py SNAP SNAP/roster.json SNAP/roster_plan.json --roster --stage STAGE

# 核准渠道并按 tier 1–5 整理 plan.json 后，检查下一轮计划
python supplement.py SNAP SNAP/plan.json SNAP/round_01.json

# 许可核准后执行补查抓取（支持跨域名 --workers 与 --max-host-403）
python supplement.py SNAP SNAP/plan.json SNAP/round_02.json --fetch --delay 1 --workers 4
```

逐条实读后在 `plan.json` 写入 `assessment`（`by`、`reason`、`result` 取 `充分`/`不足`/`低置信`/`冲突`/`身份待核`/`不可用`，非不可用须绑定 `file` 与 `block`）。

### 5.3 采集效率、用量与冻结基准评测（`measure.py`）

```bash
# 汇总抓取请求数、重复请求与缓存命中率
python measure.py SNAP/index.jsonl --collection-people N

# 汇总真实调用用量（JSON 含 calls 数组及 complete 标记）
python measure.py usage.json

# 对冻结留出集评测准确率、召回率、序位误差与风险拦截率
python measure.py predictions.json --reference reference.json --vocab labels.csv
```

---

## 六、发现新公开格式时的沉淀升级流程

当 AI 在采集新高校时发现本手册尚未覆盖、且对其他高校普遍有价值的**合规公开模式**（如新的公开邮箱编码、常见高校目录 CMS 模板、流程卡点）：
1. **先完成当前批次交付**：中途不要修改源码，避免导致当前快照与盲审指纹失效。
2. **结案时用一句大白话询问用户**：说明发现了什么新模式、能带来什么好处，问用户是否顺手沉淀进工具与 `SKILL.md`（无需用户懂代码）。
3. **仅在用户确认后更新本地副本**：以合成脱敏样例（如 `alice@example.edu`）编写通用解析逻辑、补回归单测、精简更新 `SKILL.md` 并跑通 `python -m unittest discover -v`。**绝不未经确认自动推送到公共上游仓库**；若需回馈社区，指导用户通过 Fork + PR 提交并等待维护者审核合并。

