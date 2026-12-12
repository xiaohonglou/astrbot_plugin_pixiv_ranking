"""Pixiv 排行榜定时推送插件。"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path

from astrbot.api import logger
from astrbot.api.all import AstrBotConfig, Image
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.message.message_event_result import MessageChain
try:  # 兼容旧版 AstrBot：没有 StarTools 时回退到插件数据目录
    from astrbot.core.star.star_tools import StarTools
except Exception:  # pragma: no cover
    StarTools = None
from .page_api import PageApi

PLUGIN_NAME = "astrbot_plugin_pixiv_ranking"
LOG_PREFIX = "[PixivRank]"


def _cfg(config, key, default=None):
    return config.get(key, default) if hasattr(config, "get") else default


@register(PLUGIN_NAME, "小红楼", "定时下载 Pixiv 排行榜图片推送并清理缓存", "1.0.2")
class PixivRankingPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | dict | None = None):
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self.data_dir: Path | None = None
        self.temp_dir: Path | None = None
        self._client = None
        self._cron_job_ids: set[str] = set()
        self._cron_closed = False
        self._downloader_session = None

    # ── 配置读取 ──
    def cfg(self, key, default=None):
        # 统一通过 AstrBot 注入的 self.config 读取，避免绑定固定安装路径
        try:
            return self.config.get(key, default)
        except Exception:
            return default

    async def initialize(self):
        if StarTools is not None and hasattr(StarTools, "get_data_dir"):
            data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        else:
            # 旧版 AstrBot 回退：优先用 context 的数据目录接口
            data_dir = None
            for attr in ("get_data_dir", "get_plugin_data_dir"):
                fn = getattr(self.context, attr, None)
                if callable(fn):
                    try:
                        data_dir = fn(PLUGIN_NAME)
                        break
                    except Exception:
                        data_dir = None
            if not data_dir:
                data_dir = str(Path("data") / "plugin_data" / PLUGIN_NAME)
        self.data_dir = Path(data_dir)
        self.temp_dir = self.data_dir / "cache"
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        cookie = str(self.cfg("pixiv_cookie", "") or "").strip()
        if cookie:
            self._client = "cookie"  # 标记 cookie 模式
            logger.info(f"{LOG_PREFIX} Pixiv 使用 Cookie 模式")
        else:
            self._client = None
        await self._register_cron()
        # 启动时清理过期缓存
        await self._cleanup_expired_cache(force=True)
        # 后台循环清理
        self._cleanup_task = asyncio.create_task(self._cache_cleanup_loop())
        self.page_api = PageApi(self)
        self._register_web_apis()
        logger.info(f"{LOG_PREFIX} 插件已加载")

    def _register_web_apis(self):
        routes = [
            (f"/{PLUGIN_NAME}/groups", self.page_api.groups, ["GET"], "群列表"),
            (f"/{PLUGIN_NAME}/config", self.page_api.get_config, ["GET"], "配置"),
            (f"/{PLUGIN_NAME}/config/save", self.page_api.save_config, ["POST"], "保存配置"),
        ]
        for route, handler, methods, desc in routes:
            try:
                self.context.register_web_api(route, handler, methods, desc)
            except Exception as e:
                logger.warning(f"{LOG_PREFIX} 注册WebAPI失败 {route}: {e}")

    async def terminate(self):
        self._cron_closed = True
        for jid in tuple(self._cron_job_ids):
            try:
                await self.context.cron_manager.delete_job(jid)
            except Exception as e:
                logger.warning(f"{LOG_PREFIX} 删除 CronJob 失败: {e}")
        self._cron_job_ids.clear()
        if getattr(self, "_cleanup_task", None):
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except Exception:
                pass
        if self._client is not None:
            # pixivpy-async 无 close 方法，直接释放引用即可
            self._client = None
        logger.info(f"{LOG_PREFIX} 插件已停止")

    # ── Cron 注册 ──
    async def _register_cron(self):
        try:
            cm = self.context.cron_manager
            existing = await cm.list_jobs(job_type="basic")
            for j in existing or []:
                if j.name in ("pixiv_ranking_push", "pixiv_ranking_cleanup"):
                    try:
                        await cm.delete_job(j.job_id)
                    except Exception:
                        pass
            # 解析发送窗口
            start_time = str(self.cfg("send_start_time", "09:00") or "09:00")
            end_time = str(self.cfg("send_end_time", "21:00") or "21:00")
            interval = int(self.cfg("send_interval_minutes", 60) or 60)
            interval = max(5, min(interval, 1440))
            tz = str(self.cfg("timezone", "Asia/Shanghai") or "Asia/Shanghai")

            def to_minutes(s):
                parts = str(s).split(":")
                h = int(parts[0]); m = int(parts[1]) if len(parts) > 1 else 0
                return h * 60 + m

            start_m = to_minutes(start_time)
            end_m = to_minutes(end_time)
            # 生成每个触发点的 cron 表达式（分钟 小时 * * *）
            # 用 APScheduler 的 CronTrigger 不支持间隔分钟直接，这里用多个 job 或单 job + 循环。
            # 简化：注册一个 job 每 interval 分钟触发，handler 内判断是否在窗口内。
            # 但 cron 最小粒度 1 分钟；用 "*/interval * * * *" 并在 handler 判断窗口。
            if interval >= 60:
                hours = max(1, interval // 60)
                cron_expr = f"0 */{hours} * * *"
            else:
                cron_expr = f"*/{interval} * * * *"
            job = await cm.add_basic_job(
                name="pixiv_ranking_push",
                cron_expression=cron_expr,
                handler=self._push_ranking_windowed,
                description="Pixiv 排行榜窗口推送",
                timezone=tz,
                enabled=True,
                persistent=False,
            )
            jid = getattr(job, "job_id", None)
            if jid:
                self._cron_job_ids.add(str(jid))
            logger.info(f"{LOG_PREFIX} Cron 已注册: {cron_expr} 窗口 {start_time}-{end_time} 间隔 {interval}min ({tz})")
        except Exception as e:
            logger.warning(f"{LOG_PREFIX} Cron 注册失败: {e}")

    async def _push_ranking_windowed(self):
        if self._cron_closed:
            return
        # 判断当前时间是否在窗口内
        try:
            tz_name = str(self.cfg("timezone", "Asia/Shanghai") or "Asia/Shanghai")
            from zoneinfo import ZoneInfo
            now = datetime.now(ZoneInfo(tz_name))
            cur_m = now.hour * 60 + now.minute
            start_m = self._to_minutes(str(self.cfg("send_start_time", "09:00") or "09:00"))
            end_m = self._to_minutes(str(self.cfg("send_end_time", "21:00") or "21:00"))
            if start_m <= end_m:
                in_window = start_m <= cur_m <= end_m
            else:
                in_window = cur_m >= start_m or cur_m <= end_m
        except Exception:
            in_window = True
        if not in_window:
            return
        await self._push_ranking()

    def _to_minutes(self, s: str) -> int:
        parts = str(s).split(":")
        h = int(parts[0]); m = int(parts[1]) if len(parts) > 1 else 0
        return h * 60 + m
    async def _fetch_ranking(self) -> list[dict]:
        # 每次运行时重新同步 cookie 状态，保证 WebUI 修改后立即生效
        cookie = str(self.cfg("pixiv_cookie", "") or "").strip()
        if cookie and self._client != "cookie":
            self._client = "cookie"
            logger.info(f"{LOG_PREFIX} Pixiv 切换为 Cookie 模式")
        elif not cookie and self._client == "cookie":
            self._client = None
            logger.info(f"{LOG_PREFIX} Pixiv Cookie 已清空")
        count = int(self.cfg("ranking_count", 1) or 1)
        count = max(1, min(count, 30))
        # 第三方图床：开关开启时优先使用（无论 Pixiv 是否可用）
        tp_enable = bool(self.cfg("third_party_enable", False))
        tp_url = str(self.cfg("third_party_url", "") or "").strip()
        if tp_enable and tp_url:
            try:
                import aiohttp
                url = tp_url.format(count=count)
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                        data = await resp.json(content_type=None)
                pics = None
                if isinstance(data, dict):
                    for key in ("pic", "pics", "images", "urls", "data"):
                        if isinstance(data.get(key), list):
                            pics = data.get(key); break
                if not isinstance(pics, list):
                    # maybe data itself is list
                    if isinstance(data, list):
                        pics = data
                if not isinstance(pics, list):
                    return []
                result = []
                for u in pics[:count]:
                    if isinstance(u, dict):
                        u = u.get("url") or u.get("src") or u.get("pic") or ""
                    if not u:
                        continue
                    result.append({"_cnmiw_url": str(u)})
                logger.info(f"{LOG_PREFIX} 第三方图床获取 {len(result)} 张")
                return result
            except Exception as e:
                logger.warning(f"{LOG_PREFIX} 第三方图床拉取失败: {e}")
                return []
        mode = str(self.cfg("ranking_mode", "day") or "day")
        if self._client == "cookie":
            return await self._fetch_ranking_cookie(count, mode)
        if self._client is None:
            logger.warning(f"{LOG_PREFIX} 无 Pixiv 客户端且未启用第三方图床")
            return []
        filter_r18 = bool(self.cfg("filter_r18", True))
        filter_r18g = bool(self.cfg("filter_r18g", True))
        filter_ai = bool(self.cfg("filter_ai", True))
        try:
            resp = await self._client.illust_ranking(mode=mode)
            illusts = resp.get("illusts") or [] if isinstance(resp, dict) else []
        except Exception as e:
            logger.warning(f"{LOG_PREFIX} 拉取排行榜失败: {e}")
            return []
        result = []
        for it in illusts:
            if not isinstance(it, dict):
                continue
            xr = it.get("x_restrict", 0)
            try:
                xr = int(xr)
            except (TypeError, ValueError):
                xr = 0
            if self._is_male_work(it):
                continue
            if filter_ai and self._is_ai_work(it):
                continue
            if filter_r18g and xr == 2:
                continue
            if filter_r18 and xr == 1:
                continue
            result.append(it)
            if len(result) >= count:
                break
        return result

    async def _fetch_ranking_cookie(self, count: int, mode: str) -> list[dict]:
        cookie = str(self.cfg("pixiv_cookie", "") or "").strip()
        filter_r18 = bool(self.cfg("filter_r18", True))
        filter_r18g = bool(self.cfg("filter_r18g", True))
        filter_ai = bool(self.cfg("filter_ai", True))
        import aiohttp, re
        url = f"https://www.pixiv.net/ajax/ranking/illust?mode={mode}&offset=0&limit={count * 4 + 10}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Referer": "https://www.pixiv.net/ranking.php",
            "Cookie": cookie,
        }
        timeout = float(self.cfg("request_timeout", 30.0) or 30.0)
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                    if resp.status != 200:
                        logger.warning(f"{LOG_PREFIX} Cookie 拉取排行榜失败 HTTP {resp.status}")
                        return []
                    data = await resp.json(content_type=None)
        except Exception as e:
            logger.warning(f"{LOG_PREFIX} Cookie 拉取排行榜异常: {e}")
            return []
        if not isinstance(data, dict) or data.get("error"):
            logger.warning(f"{LOG_PREFIX} Cookie 排行榜返回错误: {data.get('message') if isinstance(data, dict) else data}")
            return []
        body = data.get("body") or {}
        illusts = body.get("illusts") or body.get("thumbs") or []
        if not isinstance(illusts, list):
            return []
        result = []
        for it in illusts:
            if not isinstance(it, dict):
                continue
            xr = it.get("xRestrict", it.get("x_restrict", 0))
            try:
                xr = int(xr)
            except (TypeError, ValueError):
                xr = 0
            if filter_r18g and xr == 2:
                continue
            if filter_r18 and xr == 1:
                continue
            ai_type = it.get("aiType", it.get("illust_ai_type", 0))
            try:
                ai_type = int(ai_type)
            except (TypeError, ValueError):
                ai_type = 0
            if filter_ai and ai_type == 2:
                continue
            tags = it.get("tags") or []
            tag_names = []
            for t in tags:
                if isinstance(t, dict):
                    tag_names.append(str(t.get("name") or t.get("translated_name") or ""))
                else:
                    tag_names.append(str(t or ""))
            lowered = [n.lower() for n in tag_names]
            if self._is_male_work({"tags": [{"name": n} for n in tag_names]}):
                continue
            # 标签含 AI
            if filter_ai and any("ai" in n.lower() for n in tag_names):
                continue
            # 转换图片 URL
            thumb = it.get("url") or it.get("img") or ""
            orig_url = self._thumb_to_original(str(thumb))
            if not orig_url:
                continue
            result.append({"_cookie_url": orig_url, "title": it.get("illustTitle") or it.get("title") or ""})
            if len(result) >= count:
                break
        logger.info(f"{LOG_PREFIX} Cookie 模式获取 {len(result)} 张")
        return result

    @staticmethod
    def _thumb_to_original(url: str) -> str:
        # https://i.pximg.net/c/250x250_80_a2/img-master/img/.../xxx_p0_square1200.jpg
        # -> https://i.pximg.net/img-original/img/.../xxx_p0.jpg
        import re
        if not url:
            return ""
        u = re.sub(r"/c/\d+x\d+_\d+_[a-z0-9_]+/img-master/img/", "/img-original/img/", url)
        u = re.sub(r"_square\d+\.(jpg|png|gif|jpeg)", r".\1", u)
        u = re.sub(r"_master\d+\.(jpg|png|gif|jpeg)", r".\1", u)
        # 也处理可能的 /img-master/ 直接情况
        if "/img-master/" in u and "/img-original/" not in u:
            u = u.replace("/img-master/", "/img-original/")
        return u

    # 男性向标签过滤
    MALE_TEXT_MARKERS = (
        "男の子", "男の娘", "男性", "男子", "少年", "美少年", "青年",
        "お兄さん", "おにいさん", "兄", "弟", "おじさん", "おっさん",
        "筋肉男", "腐向け", "ボーイズラブ",
    )
    MALE_EXACT_MARKERS = (
        "male", "man", "men", "boy", "boys",
        "1boy", "2boys", "3boys", "multiple boys",
        "male focus", "bl",
    )

    @classmethod
    def _is_male_work(cls, illust: dict) -> bool:
        """标签含男性向字样（模糊）或精确命中男性向标签时判定为男性向作品。"""
        tags = illust.get("tags") or []
        names = []
        for t in tags:
            if isinstance(t, dict):
                name = str(t.get("name") or "")
                if name:
                    names.append(name)
                translated = str(t.get("translated_name") or "")
                if translated:
                    names.append(translated)
            else:
                name = str(t or "")
                if name:
                    names.append(name)
        lowered = [n.lower() for n in names]
        for marker in cls.MALE_TEXT_MARKERS:
            m = marker.lower()
            if any(m in n for n in lowered):
                return True
        for marker in cls.MALE_EXACT_MARKERS:
            if any(n == marker for n in lowered):
                return True
        return False

    @staticmethod
    def _is_ai_work(illust: dict) -> bool:
        """判定作品是否为 AI 生成（illust_ai_type=2 或标签含 AI）。"""
        try:
            if int(illust.get("illust_ai_type") or 0) == 2:
                return True
        except (TypeError, ValueError):
            pass
        tags = illust.get("tags") or []
        for t in tags:
            if isinstance(t, dict):
                name = str(t.get("name") or t.get("translated_name") or "")
            else:
                name = str(t or "")
            if name and ("ai" in name.lower() or "ＡＩ" in name.upper()):
                return True
        return False

    async def _download_one(self, illust: dict) -> str | None:
        """下载一张图到缓存，返回本地路径。"""
        url = ""
        if isinstance(illust, dict) and illust.get("_cnmiw_url"):
            url = str(illust["_cnmiw_url"])
        elif isinstance(illust, dict) and illust.get("_cookie_url"):
            url = str(illust["_cookie_url"])
        else:
            meta_single = illust.get("meta_single_page") or {}
            image_urls = illust.get("image_urls") or {}
            if isinstance(meta_single, dict):
                url = meta_single.get("original_image_url") or meta_single.get("large_image_url") or ""
            if not url and isinstance(image_urls, dict):
                url = image_urls.get("large") or image_urls.get("medium") or image_urls.get("square_medium") or ""
            meta_pages = illust.get("meta_pages") or []
            if not url and meta_pages:
                first = (meta_pages[0] or {}).get("image_urls") or {}
                url = first.get("large") or first.get("medium") or first.get("original") or ""
        if not url:
            return None
        # Lolicon 反代加速（可选）
        proxy_origins = str(self.cfg("lolicon_proxy_origins", "") or "").strip().splitlines()
        proxy_origins = [o.strip() for o in proxy_origins if o.strip()]
        # 尝试反代
        candidates = []
        for origin in proxy_origins:
            from urllib.parse import urlsplit, urlunsplit
            p = urlsplit(url)
            o = urlsplit(origin)
            candidates.append(urlunsplit((o.scheme, o.netloc, p.path, p.query, p.fragment)))
        candidates.append(url)
        import aiohttp
        timeout = float(self.cfg("request_timeout", 30.0) or 30.0)
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        }
        if "sinaimg.cn" in url or "sinaimg" in url:
            headers["Referer"] = "https://weibo.com/"
        else:
            headers["Referer"] = "https://www.pixiv.net/"
        for cu in candidates:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(cu, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                        if resp.status != 200:
                            continue
                        data = await resp.read()
                if not data:
                    continue
                # 保存
                ext = ".jpg"
                low = url.lower()
                for e in (".png", ".gif", ".webp", ".jpeg"):
                    if low.endswith(e) or e in low:
                        ext = e
                        break
                fname = f"rank_{int(time.time()*1000)}_{abs(hash(url)) % 100000}{ext}"
                fpath = self.temp_dir / fname
                fpath.write_bytes(data)
                return str(fpath)
            except Exception as e:
                logger.debug(f"{LOG_PREFIX} 下载失败 {cu}: {e}")
                continue
        return None

    # ── 推送 ──
    async def _push_ranking(self) -> bool:
        if self._cron_closed:
            return False
        illusts = await self._fetch_ranking()
        if not illusts:
            logger.warning(f"{LOG_PREFIX} 无排行榜数据")
            return False
        # 下载
        paths = []
        for it in illusts:
            p = await self._download_one(it)
            if p:
                paths.append(p)
        if not paths:
            logger.warning(f"{LOG_PREFIX} 无可用图片")
            return False
        # 确定目标
        targets = []
        # 自动：所有平台群，按白/黑名单
        wl = set(str(x) for x in (self.cfg("group_whitelist", []) or []))
        bl = set(str(x) for x in (self.cfg("group_blacklist", []) or []))
        pm = getattr(self.context, "platform_manager", None)
        instances = getattr(pm, "platform_insts", []) or []
        seen_groups = set()
        for inst in instances:
            client = getattr(inst, "bot", None) or getattr(inst, "client", None)
            if client is None or not hasattr(client, "call_action"):
                continue
            try:
                resp = await asyncio.wait_for(client.call_action("get_group_list"), timeout=5)
            except Exception:
                continue
            items = resp if isinstance(resp, list) else (resp.get("data") if isinstance(resp, dict) else [])
            if not isinstance(items, list):
                continue
            for g in items:
                if not isinstance(g, dict):
                    continue
                gid = str(g.get("group_id") or "").strip()
                if not gid:
                    continue
                if gid in seen_groups:
                    continue
                if bl and gid in bl:
                    continue
                if wl and gid not in wl:
                    continue
                seen_groups.add(gid)
                pid = getattr(inst, "meta", None)
                pid = pid().id if callable(pid) else getattr(inst, "platform_id", None) or getattr(inst, "id", None)
                if not pid:
                    try:
                        pid = inst.meta().id
                    except Exception:
                        pid = None
                if not pid:
                    continue
                targets.append(f"{pid}:GroupMessage:{gid}")
        if not targets:
            logger.warning(f"{LOG_PREFIX} 无推送目标")
            return False
        # 发送
        sent = False
        for umo in targets:
            try:
                chain = MessageChain()
                for p in paths:
                    chain.chain.append(Image.fromFileSystem(p))
                # 添加 defer cleanup 24h 后
                await self.context.send_message(umo, chain)
                logger.info(f"{LOG_PREFIX} 已推送 {len(paths)} 张到 {umo}")
                sent = True
            except Exception as e:
                logger.warning(f"{LOG_PREFIX} 推送失败 {umo}: {e}")
        # 记录缓存文件以便 24h 清理（已在 temp_dir，由 cleanup loop 处理）
        return sent

    # ── 缓存清理 ──
    async def _cleanup_expired_cache(self, force: bool = False):
        ttl = int(self.cfg("cache_ttl_hours", 24) or 24) * 3600
        now = time.time()
        try:
            for f in self.temp_dir.glob("*"):
                if not f.is_file():
                    continue
                age = now - f.stat().st_mtime
                if force or age >= ttl:
                    try:
                        f.unlink()
                    except Exception:
                        pass
        except Exception as e:
            logger.warning(f"{LOG_PREFIX} 清理缓存失败: {e}")

    async def _cache_cleanup_loop(self):
        while not self._cron_closed:
            try:
                await asyncio.sleep(3600)
                await self._cleanup_expired_cache()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"{LOG_PREFIX} 清理循环异常: {e}")

    # ── 手动命令 ──
    @filter.command("pixivrank")
    async def cmd_push(self, event: AstrMessageEvent):
        event.stop_event()
        ok = await self._push_ranking()
        if ok:
            yield event.plain_result("已触发 Pixiv 排行榜推送")
        else:
            yield event.plain_result("推送失败，请检查 cookie/网络/配置")

    @filter.command("pixivrank_now")
    async def cmd_push_now(self, event: AstrMessageEvent):
        """立即推送一次并重置发送窗口计时。"""
        event.stop_event()
        ok = await self._push_ranking()
        # 重置 cron：删除旧 job 再重新注册，使下次从现在开始计时
        try:
            cm = self.context.cron_manager
            for j in await cm.list_jobs(job_type="basic"):
                if j.name == "pixiv_ranking_push":
                    await cm.delete_job(j.job_id)
                    self._cron_job_ids.discard(j.job_id)
            await self._register_cron()
        except Exception as e:
            logger.warning(f"{LOG_PREFIX} 重置 Cron 失败: {e}")
        if ok:
            yield event.plain_result("已立即推送并重置计时")
        else:
            yield event.plain_result("推送失败，请检查 cookie/网络/配置")

    @filter.command("pixivrank_help")
    async def cmd_help(self, event: AstrMessageEvent):
        event.stop_event()
        yield event.plain_result(
            "Pixiv 排行榜定时推送\n"
            "命令：/pixivrank 手动推送一次\n"
            "命令：/pixivrank_now 立即推送并重置计时\n"
            "配置：pixiv_cookie、ranking_mode、ranking_count、send_start_time、send_end_time、send_interval_minutes、timezone、filter_r18、filter_r18g、group_whitelist、group_blacklist、cache_ttl_hours"
        )

