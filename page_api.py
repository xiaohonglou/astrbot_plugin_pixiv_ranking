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
        # 统一读 AstrBot 注入的配置对象，保证与面板同步
        c = getattr(self.plugin, "config", None)
        d = dict(c) if hasattr(c, "items") else {}
        # schema 与本文件同目录，用模块路径定位，不依赖安装位置
        schema_path = Path(__file__).resolve().parent / "_conf_schema.json"
        try:
            schema = json.loads(schema_path.read_text(encoding="utf-8-sig"))
        except Exception:
            schema = {}
        return ok({"schema": schema, "values": d})

    async def save_config(self):
        payload = await read_json({})
        if not isinstance(payload, dict) or not payload:
            return fail("没有需要保存的配置项")
        c = getattr(self.plugin, "config", None)
        if c is None:
            return fail("配置对象不可用")
        # 通过 AstrBotConfig 标准接口合并并持久化
        try:
            if hasattr(c, "save_config_async"):
                await c.save_config_async(payload)
            elif hasattr(c, "save_config"):
                c.save_config(payload)
            else:
                if isinstance(c, dict):
                    c.update(payload)
                else:
                    return fail("配置对象不支持保存")
        except Exception as e:
            logger.error(f"[PixivRank] 保存配置失败: {e}")
            return fail(f"保存配置失败: {e}")
        return ok({"ok": True})
