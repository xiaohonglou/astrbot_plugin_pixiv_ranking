from __future__ import annotations
import json
from pathlib import Path
from astrbot.api import logger


def ok(data=None, **extra):
    payload = {"success": True}
    if data is not None:
        payload["data"] = data
    payload.update(extra)
    return payload


def fail(message):
    return {"success": False, "error": str(message)}


async def read_json(default=None):
    fallback = default if isinstance(default, dict) else {}
    try:
        from astrbot.api.web import request as _request
        data = await _request.json(default=fallback)
    except Exception:
        return fallback
    return data if isinstance(data, dict) else fallback

class PageApi:
    def __init__(self, plugin):
        self.plugin = plugin
    async def groups(self):
        pm=getattr(self.plugin.context,"platform_manager",None)
        instances=getattr(pm,"platform_insts",[]) or []
        groups=[]
        for inst in instances:
            client=getattr(inst,"bot",None) or getattr(inst,"client",None)
            if client is None or not hasattr(client,"call_action"):
                continue
            try:
                import asyncio
                resp=await asyncio.wait_for(client.call_action("get_group_list"),timeout=10)
            except Exception:
                continue
            items=resp if isinstance(resp,list) else (resp.get("data") if isinstance(resp,dict) else [])
            if not isinstance(items,list): continue
            for g in items:
                if not isinstance(g,dict): continue
                gid=g.get("group_id")
                name=g.get("group_name") or g.get("name") or ""
                groups.append({"group_id":gid,"group_name":name,"name":name,"avatar":f"https://p.qlogo.cn/gh/{gid}/{gid}/"})
        return ok({"groups":groups})
    async def get_config(self):
        # 优先读内存中的 AstrBot 配置，保证与面板同步
        c = getattr(self.plugin, "config", None)
        if isinstance(c, dict) and c:
            d = dict(c)
        else:
            base=Path("/AstrBot/data/config/astrbot_plugin_pixiv_ranking_config.json")
            if not base.exists():
                base=Path("data/config/astrbot_plugin_pixiv_ranking_config.json")
            try:
                d=json.loads(base.read_text(encoding="utf-8-sig"))
            except Exception:
                d={}
        schema_path=Path("/AstrBot/data/plugins/astrbot_plugin_pixiv_ranking/_conf_schema.json")
        if not schema_path.exists():
            schema_path=Path("data/plugins/astrbot_plugin_pixiv_ranking/_conf_schema.json")
        try:
            schema=json.loads(schema_path.read_text(encoding="utf-8-sig"))
        except Exception:
            schema={}
        return ok({"schema":schema,"values":d})
    async def save_config(self):
        payload=await read_json({})
        if not isinstance(payload, dict) or not payload:
            return fail("没有需要保存的配置项")
        base=Path("/AstrBot/data/config/astrbot_plugin_pixiv_ranking_config.json")
        if not base.exists():
            base=Path("data/config/astrbot_plugin_pixiv_ranking_config.json")
        try:
            old=json.loads(base.read_text(encoding="utf-8-sig")) if base.exists() else {}
        except Exception:
            old={}
        old.update(payload)
        base.write_text(json.dumps(old, ensure_ascii=False, indent=2), encoding="utf-8-sig")
        # 更新内存配置，不替换对象（保持 AstrBotConfig 类型）
        c = getattr(self.plugin, "config", None)
        if isinstance(c, dict):
            c.clear()
            c.update(old)
        else:
            self.plugin.config = old
        # 同步到 AstrBot 配置管理器
        try:
            if hasattr(self.plugin.config, "save_config"):
                self.plugin.config.save_config()
            elif hasattr(self.plugin.config, "save_config_async"):
                await self.plugin.config.save_config_async()
        except Exception:
            pass
        return ok({"ok":True})
