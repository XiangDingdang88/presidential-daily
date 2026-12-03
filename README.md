# 总统报 · 个人专属信息获取系统

每天定时抓取 → 打分排序 → 生成中文摘要 → 输出 Markdown / Word / HTML → 发布到 GitHub Pages → 推送微信。

---

## 一、目录结构

```
总统报/
├─ brief.py             主程序（抓取、加工、渲染、发布、推送）
├─ config.json          所有配置：数据源、关键词权重、栏目配额、token
├─ method_cards.json    方法卡片库（每周轮换一期，可自己加）
├─ indicators.json      数据看板（指标与最近值，可自己改）
├─ run_daily.bat        运行入口（Windows 双击即可）
├─ 安装定时任务.bat      一键注册每天 07:00 的计划任务
├─ daily/               每天生成的产物：.md / .docx / .html
└─ logs/                运行日志（每天一个，出错另有 error-*.log）
```

## 二、每天自动发生什么

1. 读取 `config.json`，逐个抓取 14 个来源（政府网站、教育媒体、期刊 RSS、英国教育部）
2. 标题指纹去重 → 关键词加权打分 → 按栏目配额（政策 5 / 学术 3 / 国际 3 / 智库 2 / 产业 2）选出当天条目
3. 中文来源抓正文首段做摘要；英文来源机翻成中文（Google 翻译，失败自动切 MyMemory）
4. 生成三个文件到 `daily/`：`日期.md`、`日期.docx`、`日期.html`
5. 上传 `index.html`（今天这期）和 `daily/日期.html`（存档）到 GitHub Pages
6. 通过 PushPlus 推一条微信：标题 + 三条要点 + 「阅读完整简报」按钮

固定网址：**https://xiangdingdang88.github.io/presidential-daily/**

## 三、常用操作

| 想做什么 | 怎么做 |
|---|---|
| 立刻生成一期 | 双击 `run_daily.bat`，或命令行 `python brief.py` |
| 只生成本地文件、不发布不推送 | `python brief.py --no-upload --no-push` |
| 改触发时间 | `安装定时任务.bat` 里把 `07:00` 改掉，重新运行一次 |
| 加一个来源 | 在 `config.json` 的 `sources` 里加一项（见下方说明） |
| 调整某类信息权重 | 改 `keywords` 里的数字，越大越靠前 |
| 改栏目条数 | 改 `quota`，如 `"政策速递": 5` |
| 换方法卡片 | 编辑 `method_cards.json`，按周自动轮换 |
| 更新数据看板 | 编辑 `indicators.json`（记得写年份和口径） |
| 关闭推送/发布 | `push.enabled` 改 false，或运行时加 `--no-push` / `--no-upload` |

### 新增一个 HTML 列表型来源

```json
{
  "name": "某网站",
  "section": "政策速递",
  "type": "html_list",
  "url": "https://example.com/news/",
  "include": "2026",
  "enabled": true,
  "priority": 7
}
```

- `type`：`html_list`（列表页抓链接）或 `rss`（RSS/Atom）
- `include`：只保留链接里匹配这个正则的，用来过滤导航栏垃圾链接
- `priority`：基础分，政府和顶刊给 8–10，产业媒体给 5

## 四、已知限制

| 项 | 说明 |
|---|---|
| English 摘要 | 用的是免费翻译接口（Google + MyMemory 兜底），质量够读但不是"精译"；若要更好，可在 `translate` 里接入 DeepSeek 等大模型 |
| NBER 工作论文 | 2026-12-01 实测连接超时，已在 config 中关闭（`enabled: false`），网络恢复改回 true 即可 |
| 21世纪教育研究院 | 同上，站点连不通，暂时关闭 |
| 微信公众号 | 微信没有公开 RSS，公众号内容不进系统，需人工置顶查看 |
| 定时触发 | 依赖机器开机；休眠状态下任务可能不执行。日志在 `logs/run.log` |
| PushPlus | 免费额度每日有限（一般够用），微信里点开是 PushPlus 的渲染页 |

## 五、故障排查

1. 看 `logs/run.log` 和 `logs/error-*.log` 的最后几行
2. 手动 `python brief.py` 复现，看哪一行报错
3. 常见原因：
   - 网站改版 → 该来源 `include` 匹配不到，日志里这条为 0 条
   - token 失效 → GitHub 报 401、PushPlus 报 905/903，重新生成后改 `config.json`
   - 中文乱码 → Windows 控制台编码，文件本身是 UTF-8，不影响

## 六、安全提醒

`config.json` 里存着 GitHub PAT 和 PushPlus token，**不要连同这个文件夹一起发到群里或上传**。
目前 GitHub PAT 设置了 90 天过期；到期前去 GitHub 重新生成，替换 `config.json` 里的 `token` 即可。
