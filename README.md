# Pixiv图片定时推送

AstrBot 插件：定时拉取 Pixiv 排行榜（日/周/月等）图片，下载缓存后推送到群聊，并在 24 小时后自动清理缓存。排行榜数据来自 pixivic（ShareMoe）镜像，无需 Pixiv Cookie；图片走 i.pixiv.re 反代。另提供第三方图床来源与 WebUI 管理页可视化配置。

## 功能

- 定时推送：按每日发送窗口（开始/结束时间）与间隔分钟自动推送
- 手动推送：`/pixivrank` 手动触发一次
- 排行榜来源：pixivic（ShareMoe）镜像，无需 Cookie；自动跳过广告位
- 内容过滤：漫画/小说、R18、R18G、AI 作品（按标签精确匹配），均可开关
- 去重：记录已推送作品 ID 并持久化，只推送没出现过的；候选里没有新作品时本轮直接跳过，不重复发旧的
- 群白名单 / 黑名单（留空 = 全局）
- 图片反代：默认走 i.pixiv.re，可在配置里自定义 origin
- 第三方图床：开启开关后优先从自定义 URL 拉图，支持 `{count}` 占位
- WebUI 管理页：可视化编辑全部配置、群列表一键加白/黑名单
- 24h 缓存自动清理

## WebUI 管理页

在 AstrBot 面板的插件详情页打开（views/console）：

- **可视化配置**：全部配置项以「中文名 (原字段名)」显示，直接编辑后一键保存；保存时按钮显示「保存中…」防止重复提交，成功/失败均有提示。
- **群聊列表**：展示机器人已加入群的头像、群号、群名称，点击「加白名单 / 加黑名单」直接写入下方名单框；已加入名单的群对应按钮自动变灰，手动从名单中删除 ID 后按钮恢复可点。
- **操作反馈**：所有操作均有 toast 提示（成功绿色、失败红色），名单格式错误也会明确提示。
- **主题切换**：右上角按钮可在暗夜/白天模式间切换，并自动跟随面板主题。

## 命令

| 命令 | 说明 |
|------|------|
| `/pixivrank` | 手动推送一次排行榜 |
| `/pixivrank_help` | 查看帮助 |

## 配置

| 配置项 | 说明 | 默认 |
|--------|------|------|
| `ranking_mode` | 排行榜模式：day / week / month / day_male / day_female / week_original / week_rookie（数据来自 pixivic 镜像） | day |
| `ranking_count` | 每次推送图片数（1-30） | 1 |
| `send_start_time` | 每日发送开始时间 HH:MM | 09:00 |
| `send_end_time` | 每日发送结束时间 HH:MM | 21:00 |
| `send_interval_minutes` | 窗口内推送间隔（分钟，≥60 自动转为每小时表达式） | 60 |
| `timezone` | 时区 IANA 名 | Asia/Shanghai |
| `filter_ai` | 过滤 AI 作品（标签精确匹配 ai / ai生成 / AI-generated / AIGC / 人工知能 等） | true |
| `filter_manga` | 过滤漫画/小说，只保留插画 | true |
| `filter_r18g` | 过滤 R18G（xrestrict=2） | true |
| `filter_r18` | 过滤 R18（xrestrict=1） | true |
| `group_whitelist` | 群白名单，留空=全部 | [] |
| `group_blacklist` | 群黑名单 | [] |
| `cache_ttl_hours` | 缓存保留时长（小时） | 24 |
| `request_timeout` | 请求超时（秒） | 30.0 |
| `lolicon_proxy_origins` | 图片反代 origin 列表（新浪图床自动带 weibo Referer） | 空 |
| `third_party_enable` | 是否启用第三方图床（开启后优先使用） | false |
| `third_party_url` | 第三方图床接口 URL，支持 `{count}` 占位；返回 JSON 的 `pic/pics/images/urls/data` 数组字段均可识别，需自行填写 | 空 |

## 安装

1. 将插件目录放到 `data/plugins/astrbot_plugin_pixiv_ranking/`
2. 重启 AstrBot 或在插件管理中重载
3. 在面板填写 `ranking_mode` 等配置，或直接使用 WebUI 管理页（排行榜走 pixivic 镜像，无需 Cookie）
4. 如需改用第三方图床，开启 `third_party_enable` 并填写 `third_party_url`

## 过滤流程

从 pixivic 排行榜拉取后，按顺序过滤：广告位 → 漫画/小说 → R18G → R18 → AI 作品 → 无图片链接。筛完随机打乱，去掉已推送过的 ID，再取设定数量。已推送 ID 保存在插件数据目录的 `seen_ids.json`。若过滤后全是推过的作品，本轮不推送，等排行榜刷新出现新作品再发。

## 依赖

- `aiohttp`（镜像接口请求与图片下载）
