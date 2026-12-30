# Faculty Lite 2.0

面向 **AI 编程代理（Antigravity、Codex、Claude Code、Cursor 等）** 与研究人员协作的**高校学者公开信息采集、原文证据验真、学科方向分类与合规交付工具**。

无需手写爬虫或复杂配置：把本仓库克隆到本地，用任意支持仓库指令的 AI 工具打开，直接用自然语言说出你想采集的学校与院系即可。

---

## 核心特性

- **证据可回溯**：每条网页抓取都会固化原始内容 SHA-256 与结构化快照；每条学科标签必须回查到本人页面原文，杜绝模型“拍脑袋”编造邮箱、职称或学科方向。
- **礼貌与稳健采集**：按域名独立限速、跨域名并发（`--workers`）、自动处理 `gzip`/`deflate` 解压与多语言编码嗅探（含中文 `gb18030`）、自适应 403 熔断与断点缓存续跑；支持 Cloudflare/混淆邮箱解码与 Schema.org JSON-LD。
- **双模式灵活交付**：
  - **标准模式（默认）**：单方向高置信无风险条目自动分级绿通，其余由独立子代理/第二会话双盲复核与裁决，附带完整审计门禁（`--gate`）。
  - **单会话快速模式（`--fast`）**：单人单对话窗口快速跑通导出，依然执行全部单判原文与语境硬门槛检查，并在文件名、汇总表与索引中显式标注为“初判候选版”，绝不冒充正式验收版。
- **标准交付件**：一键生成 21 列固定字段的 **UTF-8 BOM `.csv`** 与带自动公式、筛选、超链接、覆盖说明、待核查清单和变更追踪的 **`.xlsx` 工作簿**，并自动回读校验一致性。
- **数据默认防泄漏**：`.gitignore` 采用严格白名单策略，默认工作区 `./runs/` 中的所有网页快照、名单、中间判定与导出表格均不会被提交到 Git。

---

## 5 分钟快速开始

### 1. 克隆并安装依赖

要求 **Python 3.10+**，唯一第三方依赖为 `openpyxl`（用于生成与回读 Excel 工作簿）：

```bash
git clone https://github.com/Anchun0104/faculty-lite.git
cd faculty-lite
python -m pip install -r requirements.txt
python doctor.py
```

看到 `"ok": true` 即表示环境就绪。

### 2. 用 AI 工具直接发起采集

用 **Antigravity / Codex / Claude Code / Cursor** 打开仓库目录（它们会自动读取 [AGENTS.md](AGENTS.md) / [CLAUDE.md](CLAUDE.md) 和 [SKILL.md](SKILL.md)），直接发送自然语言指令：

- **标准高精度模式（推荐正式建库）**
  > 帮我采集 `University of Example` 计算机学院的在职教师信息，官方目录入口是 `https://cs.example.edu/people`。按仓库规则标准模式执行，工作目录放在 `./runs/example_cs`，完成后导出 Excel 和 CSV 并跑完门禁核验。

- **单会话快速模式（适合先试跑一版）**
  > 帮我用单会话快速模式（`--fast`）先跑一版 `University of Example` 物理系教师信息，入口是 `https://physics.example.edu/faculty`，结果输出到 `./runs/example_physics`，导出初判候选版表格并汇报缺口。

- **自定义学科词表**
  > 帮我采集 `XXX University` 生物医学学院教师信息，学科方向请使用我自定义的词表 `./runs/my_labels.csv`（包含 `专业方向` 列）。

- **断点续跑 / 定向补查**
  > 继续上次 `./runs/example_cs` 的任务，对缺邮箱和缺学科方向的教师按规则做分级补查并生成修订版表格。

---

## 三档模式对比

| 对比项 | 精准风险复核（默认标准模式） | 最严全量双盲（`--strict-review`） | 单会话快速模式（`--fast`） |
|---|---|---|---|
| 复核机制 | 高置信、独立无重叠且零语境/干扰风险的研究陈述可绿通；空白、中低置信、项目成果、摘录重叠及语境风险项强制双盲 | 仅单方向高置信绿通，所有多方向强制双盲 | 单会话初判直出 |
| 证据硬门槛 | 强制（原文回查、词表、独立贡献、语境风险说明） | 强制 | 同样强制（不放行无据/词表外/仅岗位依据项） |
| 导出命令 | `python deliver.py SNAP STAGE` | `python deliver.py SNAP STAGE` | `python deliver.py SNAP STAGE --fast` |
| 审计门禁 | `python work/scholar_audit.py ... --gate` | `python work/scholar_audit.py ... --gate` | `python work/scholar_audit.py ... --gate --allow-fast` |
| 交付标识 | 正式交付文件名 | 正式交付文件名 | 文件名自动带 `_初判候选_`，Excel 汇总与索引显式标注 |
| 跨批复用 | 验收登记 `approved.json` 后可复用 | 验收登记 `approved.json` 后可复用 | 禁止当作已验收结论跨批复用 |

> **整校/大批量采集建议（防上下文膨胀）**：超过 50 人的批次，先用 `collect.py --workers 4..8` 一次性抓取落盘，再用 `python review.py SNAP --compact --shard 30` 拆分为每片 30 人的小包交由多个子代理并行分类，完成后用 `python review.py SNAP --merge-parts decision` 一键安全合并。

---

## 核心脚本与目录说明

| 文件 | 职责 |
|---|---|
| [AGENTS.md](AGENTS.md) / [CLAUDE.md](CLAUDE.md) | 面向主流 AI 代理的仓库级入口规则 |
| [SKILL.md](SKILL.md) | 供 AI 代理按步执行的完整操作手册 |
| [海外高校学者信息采集与交付通用规则.md](海外高校学者信息采集与交付通用规则.md) | 身份核对、姓名/职称/邮箱清洗、学科分类与验收规范（v1.9.2） |
| [labels.csv](labels.csv) | 默认 129 项学科方向词表（可通过 `--vocab` 替换） |
| [doctor.py](doctor.py) | 一键检查 Python 版本、依赖、规则与词表完整性 |
| [collect.py](collect.py) | 公开页面抓取、模板提取、邮箱解码（含 `data-cfemail` 与 `data-u`/`data-d` Base64）、详情页研究简介前置提取、限速熔断与缓存固化 |
| [review.py](review.py) | 名册草稿生成（`--init-roster`）、紧凑句索引盲包、大校分片与合并（`--shard`/`--merge-parts`）、精准风险筛选（`--needs-review`/`--strict-review`）、双盲/快速裁决与复用合并 |
| [supplement.py](supplement.py) | 缺失字段的五级来源补查规划与抓取 |
| [deliver.py](deliver.py) | 导出 21 列 CSV + 7 表 XLSX，支持 `--fast`、`--previous` 变更追踪与 `--verify` 全量回读 |
| [work/scholar_audit.py](work/scholar_audit.py) | 只读独立审计与发布门禁（`--gate` / `--allow-fast`） |
| [measure.py](measure.py) | 抓取缓存命中率、真实 token 用量与冻结基准评测 |
| [examples/](examples/) | `roster.json`、`decision.json`、`plan.json` 的最小合法字段样例 |

---

## 运行自动化测试

```bash
python -m unittest discover -v
```

---

## 合规边界与社区协作门槛

1. **只采公开、礼貌抓取**：仅限采集高校及学术机构公开可访问的教职人员学术信息，遵守目标站点许可与限速（强制 `--delay >= 1`）。严禁脚本或 AI 自动绕过登录墙、验证码或反爬挑战；若公开页仅限制脚本访问，可由用户本人在浏览器正常打开另存 HTML 后经 `--html` 离线导入。
2. **数据与隐私隔离**：所有采集快照、名单与导出文件仅留存本地 `./runs/`，绝不提交到 Git。
3. **持续演进与 PR 审核**：AI 在采集新学校时如发现值得复用的合规公开模式（如新的公开邮箱编码），会在本批结案后用一句话询问是否沉淀到**本地副本**；如需回馈上游仓库，请通过 **Fork → Pull Request** 提交脱敏通用实现与合成单测，经 CI 自动测试、防隐私文件检查及仓库维护者审核后方可合并入 `main`。

## License

[MIT](LICENSE)
