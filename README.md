# lan-yu-data

蓝鱼工作台的每日数据采集仓库。GitHub Actions 默认每天北京时间 08:00 执行，也支持手动触发。

## 采集内容

| 数据 | 来源 | 范围 |
|---|---|---|
| 抖音日榜 | TikHub 视频热榜 API | 7 个赛道，每赛道最多 5 条 |
| Amazon 榜单 | Amazon Best Sellers 公开页面 | 4 个类目，每类目最多 20 条 |

当前 Amazon 采集字段包括标题、ASIN、价格、评分、评论数和商品链接。它不是商品详情页全量采集器，也不提供可验证的真实销量。

## 稳定性改进

- 抖音与 Amazon 独立采集、独立记录状态；单个赛道/类目失败不影响其他任务。
- 对网络超时、连接错误和部分服务器错误进行有限次数的指数退避重试。
- 遇到 Amazon 403、429 或验证码页面时停止该类目请求，不尝试绕过平台限制。
- 对采集结果做最低数量校验，避免把验证码页/结构变化误判为成功。
- 失败时沿用上次有效数据，同时标记 `stale`、`lastError`；旧数据不会伪装成实时数据。
- 使用原子写入更新 `data/latest.json`，避免中断时生成损坏文件。
- 每次运行保存 `data/history/` 快照。
- GitHub Actions 增加写权限、并发控制、运行摘要和推送冲突重试。
- 时间统一记录为北京时间（Asia/Shanghai）。

## 配置

在仓库 Settings → Secrets and variables → Actions → New repository secret 中添加：

- `TIKHUB_API_KEY`：TikHub API Key。未配置时抖音任务会跳过，Amazon 仍可单独运行。

确认 Settings → Actions → General → Workflow permissions 允许读写仓库内容（工作流已声明 `contents: write`，组织策略仍可能限制）。

## 手动运行

GitHub → Actions →「每日采集」→ Run workflow。

也可以本地运行：

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
export TIKHUB_API_KEY='你的密钥'
python scripts/scrape_all.py
```

仅采集一个来源：

```bash
python scripts/scrape_all.py --skip-amazon
python scripts/scrape_all.py --skip-douyin
```

## 数据文件

- `data/latest.json`：最新数据，保留原前端使用的 `douyin` 和 `amazon` 字段，并增加 `runStatus` 状态信息。
- `data/history/`：每次成功写入后的历史快照。

建议前端读取 `status` / `stale` 字段：若数据标记为 `stale`，应展示“历史数据/非本次更新”，并显示 `lastSuccessAt`。旧版本商品记录没有币种字段，前端会显示“币种未知”，不会擅自按美元或人民币解释。

原始数据地址：

```text
https://raw.githubusercontent.com/xushan628/lan-yu-data/main/data/latest.json
```

## 重要限制

- Amazon 可能因访问限制、页面结构变化或地区策略导致采集失败；本项目不保证持续可用，也不通过验证码绕过或 IP 轮换规避平台限制。
- `AMAZON_MIN_ITEMS` 默认 5，少于该数量视为不完整结果并保留旧数据；可按实际页面结构调整。
- TikHub API 有独立额度与费用，具体以服务商账户显示为准。失败或额度不足会在状态中体现。
- 本项目采集的排名、价格、评分和评论数是页面展示数据，不等于真实销量或完整市场数据。
- 仓库若为 Public，采集结果也会公开。请勿把 API Key 写入代码或 JSON；如需私有数据请使用 Private 仓库并检查前端访问权限。
