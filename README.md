# 抖音下载台（douyin-webui）

给 [douyin-downloader](https://github.com/jiji262/douyin-downloader) 下载引擎配的 **Web 控制台**：
在浏览器里粘贴主页链接、收藏夹链接或 App 分享口令，就能把指定抖音账号的**作品、点赞、收藏、合集**
批量下载到本地，支持博主订阅、任务队列、实时进度与文件浏览。

> 本项目只做「取回你自己有权访问的内容」这件事。请遵守抖音用户协议与当地法律，
> 仅用于个人学习与内容备份，不要用于二次分发或商业用途。

![下载页](docs/screenshots/01-download.png)

---

## 功能

- **一次粘贴，批量下载**：链接可多条混贴，也支持直接粘贴 App 分享的**口令 {{PASSWORD_2n0b2kyf}}**（按【标题】自动解析成链接）
  - **作品**：主页发布的全部视频（含置顶）
  - **点赞**：该账号点赞过的视频（需作者未隐藏点赞列表）
  - **收藏**：公开收藏夹；也可直接粘贴 `https://www.douyin.com/collection/…` 下载指定收藏夹
  - **合集**：主页创建的合集视频
- **按博主归档**：默认保存到 `下载根目录/博主昵称/`，任务仍是独立记录，重复作品按作品 ID 去重
- **博主订阅**：定时拉取主页更新（间隔 5 分钟 ~ 7 天），新作品自动入库，已下载的自动跳过，失败自动重试
- **任务队列**：排队 / 进行中 / 已完成 / 部分完成 / 失败 / 中断，实时进度条、逐条日志、阶段检查点
- **任务管理**：分页、状态筛选、关键词搜索、批量取消/重试/删记录、运行诊断
- **文件操作**：任务卡片内直接浏览文件、在线预览、单文件下载、复制目录路径
- **Cookie 管理**：网页里直接粘贴浏览器 Cookie，保存后自动剥离其它设备的验证项
- **零构建前端**：原生 HTML/CSS/JS，没有 Node 依赖，改完刷新即可

![下载任务](docs/screenshots/02-tasks.png)

---

## 快速开始

### 方式一：Docker Compose（推荐）

```bash
git clone https://github.com/gangsnapao/douyin-webui.git
cd douyin-webui
cp .env.example .env        # 可选：调整内存上限与下载目录
docker compose up -d --build
```

打开 `http://<你的机器 IP>:8899`。

- 下载目录默认是仓库下的 `./downloads/`；想放到大盘上，在 `.env` 里设置 `DOUYIN_DOWNLOAD_DIR=/绝对路径`，
  容器会按**同一路径**挂载，网页「设置 → 下载根目录」里填同一个路径即可
- 配置、Cookie、任务记录保存在 `./data/`（容器内 `/data`）
- 健康检查 `GET /api/health`；默认容器内存上限 3 GiB，小内存设备请下调并发或上调 `DOUYIN_MEMORY_LIMIT`

群晖 / 威联通 / Unraid / TrueNAS 的用法一致：把仓库放到存储池里，用 Container Manager 之类的
「项目 / Compose」功能指向 `docker-compose.yml` 即可。

### 方式二：本地直接跑

仓库已内嵌引擎（`engine/`，douyin-downloader 2.1.1），克隆后不需要再拉一份引擎。

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt -r engine/requirements.txt

# 需要浏览器采集时（点赞/收藏/万条级列表）额外装一次 Chromium
python -m playwright install chromium

python -m uvicorn webui.app:app --host 0.0.0.0 --port 8899
```

打开 `http://127.0.0.1:8899`，接口文档在 `/docs`。

> 如果把引擎放在别处，用 `DOUYIN_ENGINE=/path/to/douyin-downloader` 指定。

---

## 使用步骤

1. **（可选但强烈建议）设置 Cookie** —— 点赞、收藏、高频请求都依赖它
   - 浏览器登录 [douyin.com](https://www.douyin.com)，`F12` → `Application` → `Cookies` → `www.douyin.com`
   - 复制整串 Cookie（`ttwid=…; odin_tt=…; sessionid=…`），在网页右上角「设置 → 抖音 Cookie」粘贴保存
2. **新建下载任务**：粘贴主页 / 收藏夹链接或分享口令，勾选下载范围，「每类数量上限」填 `0` 表示全部
3. **提交**：每个任务自动建独立目录，卡片里可以看实时进度、日志和已经落盘的文件，随时取消或重试
4. **订阅博主**（可选）：在「订阅」页填主页或作品链接，设置抓取间隔，之后新作品会自动下载

![订阅博主](docs/screenshots/03-subscriptions.png)

---

## 设置项

![设置](docs/screenshots/04-settings.png)

网页「设置」里可以调整：下载根目录、画质、并发任务数、单任务线程、代理、最低可用磁盘空间、
是否下载置顶作品、是否按博主昵称建目录、是否额外保存封面/音乐/JSON。

服务端配置通过环境变量（见 `.env.example`）：

| 变量 | 说明 |
|:---|:---|
| `WEBUI_DATA` | 配置与任务记录目录，默认 `./data` |
| `WEBUI_DOWNLOADS` | 允许写入的下载根目录（白名单），默认 `./downloads` |
| `WEBUI_API_TOKEN` | 设置后 `/api/*` 需要 `Authorization: Bearer <token>`；留空表示内网免认证 |
| `WEBUI_SMTP_*` | 可选的邮件告警（STARTTLS / SSL），配置后连续失败会发信 |
| `DOUYIN_ENGINE` | 引擎目录，默认自动查找 `engine/` |
| `DOUYIN_DOWNLOAD_DIR` | Compose 用的宿主下载目录，同路径挂载进容器 |

数据目录（`./data/`）：

| 文件 | 作用 |
|:---|:---|
| `settings.json` | 网页设置 |
| `.cookies.json` | 抖音 Cookie（权限 600，**不要提交、不要外传**） |
| `tasks.json` | 任务记录与日志（写入前保留 `.bak`） |
| `subscriptions.json` | 订阅、抓取间隔与最近结果 |

---

## 常用接口

| 方法 | 路径 | 说明 |
|:---|:---|:---|
| `GET` | `/api/health` | 引擎/Cookie/磁盘健康状态 |
| `GET` | `/api/capabilities` | Chromium、FFmpeg、Playwright 等前置条件探测 |
| `GET` | `/api/tasks` | 任务列表，支持 `page`、`page_size`、`status`、`q` |
| `POST` | `/api/tasks/batch` | 批量 `cancel` / `retry` / `delete`（最多 100 条） |
| `GET` | `/api/tasks/{id}/files` | 任务目录文件列表（最多 5000 个，扫描上限 2 万项） |
| `GET` | `/api/diagnostics` | 磁盘、引擎、队列与持久化告警 |
| `GET` | `/api/subscriptions/{id}/tasks` | 订阅最近任务 |

完整定义见启动后的 `/docs`。

---

## 目录结构

```
douyin-webui/
├── webui/                  # FastAPI 后端
│   ├── app.py              # API + 静态前端托管
│   ├── manager.py          # 任务队列与分阶段执行
│   ├── engine.py           # 调用下载引擎
│   ├── settings.py         # 设置存取
│   ├── task_store.py       # 任务持久化
│   ├── subscription_store.py
│   ├── cookie_vault.py     # Cookie 加密存储
│   └── redaction.py        # 日志脱敏
├── web/                    # 原生前端（index.html / app.js / styles.css）
├── engine/                 # 内嵌下载引擎（MIT，见 engine/LICENSE）
├── docs/screenshots/       # README 截图
├── tests_webui/            # 轻量测试
├── Dockerfile / docker-compose.yml
└── requirements.txt
```

---

## 注意与限制

| 事项 | 说明 |
|:---|:---|
| 风控 | 抖音有频率限制。保持默认并发、不要短时间高频提交；遇到 `UPSTREAM_EMPTY` 等几分钟再试 |
| 采集方式 | 列表接口有 Argus 风控拦截时，会自动用 Chromium 打开真实页面滚动采集，首次会慢几十秒 |
| 点赞 | 作者隐藏了点赞列表时只能拿到空结果，这是平台限制 |
| 收藏 | 只能下载**公开**收藏夹；自己的私有收藏需要登录 Cookie |
| Cookie 过期 | 任务报错提示登录失效时，重新复制 Cookie 保存即可 |
| 磁盘保护 | 默认最低可用空间 1 GiB，在入队、开始、阶段开始前检查；不是持续写入限额 |
| 认证 | 默认无认证，**只建议在可信内网使用**；对公网开放请设置 `WEBUI_API_TOKEN` 并加反代/HTTPS |

---

## 常见问题

**Q：任务立刻失败？**
先看卡片的「查看日志」。多数是 Cookie 没设置/已过期，或链接不是抖音的页面链接。

**Q：视频存哪了？**
卡片上会显示完整目录，「复制路径」后到文件管理器里定位。

**Q：能下载别人的收藏夹吗？**
公开的可以：贴对方主页链接并勾选「收藏」，或直接粘贴该收藏夹链接。未公开的只有账号本人可见。

---

## 许可证

本仓库代码以 [MIT](LICENSE) 发布。
下载能力来自 [jiji262/douyin-downloader](https://github.com/jiji262/douyin-downloader)（MIT），
`engine/` 为其原样内嵌副本，版权归原作者所有。

README 截图取自本项目的演示数据集，账号信息均为虚构。