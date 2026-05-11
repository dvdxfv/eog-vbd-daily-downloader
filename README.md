# Payne / EOG VIIRS VBD 日数据自动下载

## 1. 项目一句话

> 一个为科研场景批量、稳定下载 [EOG VIIRS VBD 日数据](https://eogdata.mines.edu/wwwdata/viirs_products/vbd/v23-pub/global/final/daily/)（`.csv` / `.csv.gz`）的小工具：登录 OAuth、拉目录清单、按日期顺序下载，并支持断点续传与自动重试。

---

## 2. Why I Built This

我做这个项目，最初是为了帮女朋友处理日常科研里反复出现的一件事：VBD 日数据文件多、单个体积不小，网站需要登录，网络稍有不稳就容易下断、下乱、下重复。

如果完全靠浏览器手动点选，不仅要花大量时间守在旁边，还很难保证「到底下全了没有」「有没有坏文件」。所以我把流程收成一条命令：慢一点可以接受，但一定要**可恢复、可对账、可复跑**。

---

## 3. The Real Problem

真正要解决的问题不是「写个爬虫抓网页」，而是：

- **用户是谁**：需要做 VIIRS / VBD 相关分析的研究者（这里是我女朋友的课题场景）。
- **原来怎么做**：在浏览器里登录 EOG，打开目录页，逐个保存；中断后要自己回忆进度。
- **哪里最麻烦**：会话过期、 chunked 传输中断、重复文件、0 字节与半成品（`.part`）残留、以及**很难客观证明「本地与远端清单一致」**。
- **为什么普通脚本不够**：缺重试与续传、缺会话重建、缺与远端 `size` 的对账时，很容易「看似跑完其实漏了一堆」。

所以这个仓库的价值在于：**把「下载」做成接近可靠传输任务**，而不是一次性脚本。

---

## 4. My Product Thinking

- **先解决「能下完」再谈「有多快」**：默认更偏稳健（重试、重登、校验），而不是盲目并发压站。
- **把站点相关逻辑收口**：登录、解析目录索引、判断是否掉登录，与「通用下载引擎」分开，方便以后换路径或换目录结构时少改代码。
- **给人可观测性**：清单缓存、进度、质量报告，让「我下完了」变成可核对的事实，而不是感觉。

---

## 5. Workflow

```text
配置账号（建议环境变量）
    ↓
OAuth 登录，拿到会话 Cookie
    ↓
抓取 Apache 目录页，解析文件列表（按日期排序）
    ↓
缓存 listing.tsv，便于对账与排错
    ↓
逐个/少量并发下载（.part 断点续传 + 重试）
    ↓
会话异常时自动重登
    ↓
生成本地完整性 / 质量报告（JSON），核对数量与异常文件
```

---

## 6. Core Features


| 功能                 | 解决的问题                      |
| ------------------ | -------------------------- |
| OAuth 登录 + 会话保持    | 目录与文件均需认证，无会话则无法批量下载       |
| 目录解析与日期排序          | 按研究习惯从旧到新或有序拉取，避免乱序漏下      |
| `.part` 断点续传       | 网络中断后从上次进度继续，而不是从零开始       |
| 自动重试 + 指数退避        | 抖动、IncompleteRead 等瞬时错误可自愈 |
| 会话过期检测与重登          | 长时间任务中 token/cookie 失效不再致命 |
| 清单缓存 `listing.tsv` | 远端到底有多少文件、本地为何对不上，一眼能查     |
| 质量/完整性报告 JSON      | 把「下完了」变成可核对的统计结果           |


---

## 7. What I Built

```text
Language: Python 3
HTTP: requests（Session / OAuth 表单登录 / 流式下载）
CLI 体验: tqdm 进度条（若已安装）
并发: 少量线程并发下载（可配置），兼顾礼貌与速度
输出: vbd_daily/ 数据目录；.scratch/ 运行缓存与日志；若干 JSON 报告
```

脚本入口：`download_vbd.py`。数据站点路径以脚本内 `BASE_URL` 为准（当前为 EOG `v23-pub` 日数据目录）。

---

## 8. Demo

截图统一放在 [`jietu/`](jietu/)，文件名已改为**仅含字母、数字与连字符**（并去掉原文件名前的**前导空格**——该空格会导致路径错误、图片无法加载）。一般 Markdown 预览均可正常渲染。若 Obsidian 中仍不显示，请确认本文件与 `jietu` 文件夹的相对位置未变，或改用 Wikilink：`![[jietu/01-payne-eog-homepage.png]]` 等。Windows 资源管理器里「类型」可能把 `.csv` 显示成 Excel/工作表，**以文件扩展名为准**。

### 1. Payne Institute 上的 EOG 首页与注册提示

数据托管在科罗拉多矿业学院 **Earth Observation Group (EOG)**；页面提示需**免费注册账号**后才能下载，对应脚本必须先完成登录再访问目录与文件。

![Payne Institute / EOG 首页：需注册后访问数据](jietu/01-payne-eog-homepage.png)

### 2. EOG 账号登录页（与脚本表单登录一致）

登录入口为「Sign in to your account」表单；`download_vbd.py` 会解析页面中的 `kc-form-login` 并 POST 凭证以获取会话 Cookie。

![EOG 账号登录页](jietu/02-eog-sign-in.png)

### 3. 浏览器中的 VBD 日数据目录（Apache 索引）

公开路径大致为 `wwwdata → viirs_products → vbd → v23-pub → global → final → daily`。列表中的 `VBD_npp_dYYYYMMDD_...` 即脚本 `parse_listing` 所解析的远端清单（示例截图中含 `.csv` 与 `.kmz`；本仓库下载逻辑可按扩展名过滤，当前配置为 `.csv` / `.csv.gz`）。

![网页端 VBD v23 日数据目录列表](jietu/03-web-vbd-daily-directory.png)

### 4. 本地下载结果示例（2019 年 12 月多日）

资源管理器中连续多日的 `VBD_npp_d...` 文件，体现批量拉取后的命名规则与本地留存；可与 `.scratch/listing.tsv` 及质量报告对账。

![本地已下载的 VBD 日文件（2019-12 示例）](jietu/04-local-vbd-files-201912.png)

### 5. 本地下载结果示例（2024 年 4 月）

另一段时间窗口的日文件，单日体积差异较大属正常现象；脚本下载后可用报告 JSON 检查缺失、0 字节与异常副本。

![本地已下载的 VBD 日文件（2024-04 示例）](jietu/05-local-vbd-files-202404.png)

---

## 9. Hard Parts

- **认证链路**：不是静态链接直链，需要走 Keycloak 表单登录并维持 `mod_auth_openidc_session` 一类 Cookie；站点改版即需跟进选择器。
- **长任务稳定性**：下载量大时，「断网、超时、半包、会话过期」会组合出现，必须把重登、续传、重试设计成默认路径而非事后补丁。
- **对账比下载更难**：解析目录、过滤扩展名（`.csv` / `.csv.gz`）、对照远端 `size`、清理历史 `.part` 与重复副本，这些决定了科研数据是否可信。

---

## 10. What I Learned

把「科研下载」当成小型批处理作业后，优先级会变得很清楚：**可恢复性、可观测性、可重复运行**，比「一次写完能跑」重要得多。另一点是，把站点逻辑与通用下载逻辑拆开，会显著降低以后维护成本。

---

## 11. Current Limitations

- 依赖目标站点目录页 HTML 结构；若 EOG 改版，需要更新解析正则或逻辑。
- 并发度需自控，避免对公共数据服务造成不友好压力。
- 公开仓库中**永远不要**提交账号密码；本项目以环境变量注入凭证（见附录 A）。

---

## 12. Next Steps

- ~~将账号密码改为环境变量~~（已改为仅读取 `EOG_USERNAME` / `EOG_PASSWORD`）；若曾在别处泄露过明文密码，请尽快在 EOG 侧**改密**。
- 为 `parse_listing` 增加单元测试夹具（保存脱敏的示例 HTML）。
- 按需补充命令行参数：仅下载日期区间、仅校验模式、指定输出目录等。

---

## 13. One Sentence Summary

> 这是一个把 EOG VBD 日数据批量下载从「手工守浏览器」变成「可断点、可对账的自动化任务」的小项目，源于真实的科研陪伴场景。

---

## 附录 A：快速运行

1. 安装依赖（建议使用虚拟环境）：

```powershell
cd <本仓库根目录>
pip install -r requirements.txt
```

2. 配置 EOG 注册账号（**不要写进代码**；本仓库已用 `.gitignore` 忽略 `.env`）：

```powershell
$env:EOG_USERNAME = "你在 EOG 注册的邮箱"
$env:EOG_PASSWORD = "你的密码"
python download_vbd.py
```

也可复制 `.env.example` 为 `.env` 后自行用本地工具注入环境变量（本脚本默认只读进程环境，不自动加载 `.env`，需由 shell 或 `setx` / 系统设置提供变量）。

流程结束后，可在本机查看 `.scratch/listing.tsv`、`vbd_daily/` 及运行生成的 JSON 报告做对账（这些路径默认**不会**提交到 Git）。

---

## 附录 B：目录里各文件是做什么的


| 路径                             | 说明           |
| ------------------------------ | ------------ |
| `download_vbd.py`              | 下载主程序        |
| `vbd_daily/`                   | 下载得到的数据文件    |
| `.scratch/listing.tsv`         | 最近一次解析到的远端清单 |
| `csv_integrity_report.json`    | CSV 完整性检查结果  |
| `download_quality_report.json` | 下载完整性 / 质量汇总 |
| `download_pause_log_*.txt`     | 历史运行日志（若有）   |


---

## 附录 C：换站点时如何复用

别把全部代码重写，只改「站点相关」小块：

- **通用部分**（尽量不动）：重试、续传、校验、日志、并发控制。
- **站点部分**（要改）：`login(session)`、`fetch_listing(session)`、`is_auth_expired(resp)`。

文件列表建议统一为：

```python
{"name": "...", "url": "...", "mtime": "...", "size": "..."}
```

换站实操顺序：先打通「登录 + 下载 1 个文件」，再接入重试与续传，最后做断网、过期、重启三类故障演练。

---

## 附录 D：常见报错


| 现象                                        | 处理思路                                     |
| ----------------------------------------- | ---------------------------------------- |
| `ChunkedEncodingError` / `IncompleteRead` | 多为网络中断，脚本会自动重试；持续失败检查代理与防火墙              |
| `WinError 32/183`                         | 文件被占用或重名；结束旧进程，清理残留 `.part`              |
| 清单数量突然变少（例如从一千多变成几十）                      | 检查扩展名过滤是否包含 `.csv.gz`、登录是否失效、解析是否仍匹配页面结构 |


---

## 附录 E：数据快照（示例，2026-04-21 核查）

以下摘自当时一次完整对账结果，**仅作说明**；你本地应以最新报告为准。

- 目标文件数：`1724`
- 本地完成：`1724`（100%）
- 缺失 / 额外 / `.part` 残留 / 0 字节 / CSV 解析错误：均为 `0`
- 日期覆盖率：100%（`1694/1694`）

---

## 附录 F：安全提醒（务必）

- **不要将真实账号密码提交到公开 Git 仓库**；请使用环境变量或私密配置，并定期轮换密码。
- 控制并发与频率，遵守目标站点的使用政策与学术伦理。

---

## 附录 G：推送到 GitHub（本机无 `gh` 时用网页 + Git）

推送前建议再确认**不会**把数据带进远程：

```powershell
cd <本仓库根目录>
git ls-files
```

应只看到脚本、`README.md`、`requirements.txt`、`.gitignore`、`.env.example`、`jietu/*.png`，**不应**出现 `vbd_daily/`、`.scratch/`、`*.json` 报告等。

在 GitHub 网页上：**New repository** → 仓库名建议直接用 **`eog-vbd-daily-downloader`**（与下文命令一致，省得改两处）→ 选 **Public** → **不要**勾选 “Add a README” / “Add .gitignore”（保持空仓库），创建。

**说明**：`git push` 会把 `main` 上**已经 commit 过的全部文件**推到 GitHub，其中**已经包含**本仓库里的 `README.md`、`jietu/` 截图、脚本等，**没有**「单独再传 README」这一步；远程看到的 README 就是本地这份。

在本机只需把下面命令里的 **`YOUR_GITHUB_USERNAME`** 换成你的 GitHub 用户名（仓库名保持 `eog-vbd-daily-downloader` 不变，且须与网页上新建的仓库名一致）：

```powershell
cd <本仓库根目录>
git remote add origin https://github.com/YOUR_GITHUB_USERNAME/eog-vbd-daily-downloader.git
git push -u origin main
```

若曾执行过 `git remote add` 填错地址，可先：`git remote remove origin`，再重新 `add`。

若远程建库时带了 README 导致拒绝推送，可先 `git pull origin main --rebase` 再 `git push`，或改用空库重建。

**提交作者**：本仓库已用仅作用于该目录的 `git config user.name` / `user.email` 完成首次提交。若要与 GitHub 主页展示一致，可在该目录执行：

```powershell
git config user.name "你的显示名"
git config user.email "你的邮箱或 GitHub noreply 地址"
git commit --amend --reset-author --no-edit
```

再 `git push`（若已推送过，需 `git push --force-with-lease`，请谨慎）。

可选安装 [GitHub CLI](https://cli.github.com/) 后，可用 `gh auth login` 与 `gh repo create` 一条龙创建并推送。