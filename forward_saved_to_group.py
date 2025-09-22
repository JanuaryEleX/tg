import asyncio
import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional
import time


STATE_PATH = Path("state.json")


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default.copy()
    with path.open("r", encoding="utf-8") as f:
        try:
            return json.load(f)
        except Exception:
            return default.copy()


def save_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def load_config(path: str = "config.json") -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def build_proxy(cfg: dict):
    proxy_cfg = cfg.get("proxy", {}) or {}
    if not proxy_cfg.get("enabled", False):
        return None
    proto = (proxy_cfg.get("protocol") or "socks5").lower()
    host = proxy_cfg.get("address", "127.0.0.1")
    port = int(proxy_cfg.get("port", 7890))
    import socks
    if proto in ("socks5", "socks"):
        return (socks.SOCKS5, host, port, True)
    elif proto in ("http", "https"):
        return (socks.HTTP, host, port, True)
    else:
        logging.warning("未识别的代理协议 %s，已回退为 SOCKS5", proto)
        return (socks.SOCKS5, host, port, True)


async def resolve_target_entity(client, target_config) -> Any:
    from telethon.utils import get_peer_id

    # str: username/@link/invite
    if isinstance(target_config, str):
        return await client.get_entity(target_config)

    # int: signed peer id (-100...) 或正数 id
    if isinstance(target_config, int):
        async for dialog in client.iter_dialogs():
            try:
                if get_peer_id(dialog.entity) == int(target_config):
                    return dialog.entity
            except Exception:
                continue
        raise RuntimeError(
            "无法通过数字ID解析目标群组。请在 config.target_group 中提供用户名或邀请链接。"
        )

    raise ValueError("config.json 中的 target_group 类型不受支持")


def is_service_message(msg) -> bool:
    from telethon.tl.types import MessageService

    return isinstance(msg, MessageService)


async def forward_album_or_single(client, target, items: List[Any], state: Dict[str, Any]) -> None:
    from telethon.errors import FloodWaitError, RPCError
    from telethon.errors.rpcerrorlist import MessageIdInvalidError, SlowModeWaitError

    if not items:
        return
    ids = [m.id for m in items]
    try:
        await client.forward_messages(entity=target, messages=ids, from_peer="me")
        return
    except (FloodWaitError, SlowModeWaitError) as e:
        wait = int(getattr(e, "seconds", 5)) + 1
        wait_until = int(time.time()) + wait
        state["wait_until"] = wait_until
        save_json(STATE_PATH, state)
        logging.warning("触发速率限制：需等待 %s 秒（直到 %s）", wait, wait_until)
        await asyncio.sleep(wait)
        state.pop("wait_until", None)
        save_json(STATE_PATH, state)
        await client.forward_messages(entity=target, messages=ids, from_peer="me")
    except MessageIdInvalidError:
        # 回退为逐条转发
        logging.info("批量转发失败，回退为逐条转发")
        for mid in ids:
            await client.forward_messages(entity=target, messages=mid, from_peer="me")
    except RPCError as e:
        logging.warning("出现 RPCError %s，退避 60 秒后重试一次", e.__class__.__name__)
        await asyncio.sleep(60)
        await client.forward_messages(entity=target, messages=ids, from_peer="me")


async def run_forward(cfg: dict, start_from_id: Optional[int] = None, limit: Optional[int] = None, dry_run: bool = False):
    from telethon import TelegramClient

    api_id = int(cfg["api_id"])  # type: ignore
    api_hash = str(cfg["api_hash"])  # type: ignore
    session_file = cfg.get("session_file", "session")
    timeout = int(cfg.get("timeout_seconds", 30))
    retries = int(cfg.get("connection_retries", 5))
    use_ipv6 = bool(cfg.get("use_ipv6", False))

    proxy = None
    if (cfg.get("proxy", {}) or {}).get("enabled", False):
        try:
            proxy = build_proxy(cfg)
        except Exception as e:
            logging.warning("代理配置创建失败: %s", e)

    log_level = (cfg.get("log_level") or "INFO").upper()
    logging.getLogger().setLevel(getattr(logging, log_level, logging.INFO))

    if proxy:
        logging.info("使用代理: %s:%s (%s)", cfg.get("proxy",{}).get("address"), cfg.get("proxy",{}).get("port"), cfg.get("proxy",{}).get("protocol"))
    client = TelegramClient(
        session_file,
        api_id,
        api_hash,
        proxy=proxy,
        connection_retries=retries,
        timeout=timeout,
        use_ipv6=use_ipv6,
    )

    state = load_json(STATE_PATH, {"last_id": 0})
    last_id = int(start_from_id if start_from_id is not None else state.get("last_id", 0))

    await client.start(phone=cfg.get("phone_number"))
    target = await resolve_target_entity(client, cfg.get("target_group"))
    logging.info("已解析目标: %s", getattr(target, "title", str(target)))

    processed = 0
    pending_album: List[Any] = []
    current_gid = None

    # configurable send pacing to reduce flood risk
    send_delay = float(cfg.get("send_interval_seconds", 1.0))
    loop_delay = float(cfg.get("loop_delay_seconds", 0.2))

    # respect persisted wait window if exists
    wait_until = int(load_json(STATE_PATH, {}).get("wait_until", 0) or 0)
    now = int(time.time())
    if wait_until > now:
        remain = wait_until - now
        logging.warning("检测到限速等待，休眠 %s 秒后继续", remain)
        await asyncio.sleep(remain)
        st = load_json(STATE_PATH, {"last_id": 0})
        st.pop("wait_until", None)
        save_json(STATE_PATH, st)

    async for m in client.iter_messages("me", reverse=True, min_id=last_id):
        if limit is not None and processed >= limit:
            break

        if is_service_message(m):
            # 先冲掉可能积攒的专辑
            if pending_album:
                if not dry_run:
                    await forward_album_or_single(client, target, pending_album, state)
                last_id = pending_album[-1].id
                state["last_id"] = last_id
                save_json(STATE_PATH, state)
                processed += len(pending_album)
                pending_album = []
                current_gid = None
            continue

        gid = getattr(m, "grouped_id", None)

        if gid is None:
            # 切换到单条前，先冲掉上一组专辑
            if pending_album:
                if not dry_run:
                    await forward_album_or_single(client, target, pending_album, state)
                last_id = pending_album[-1].id
                state["last_id"] = last_id
                save_json(STATE_PATH, state)
                processed += len(pending_album)
                pending_album = []
                current_gid = None

            # 单条消息
            if not dry_run:
                await forward_album_or_single(client, target, [m], state)
            last_id = m.id
            state["last_id"] = last_id
            save_json(STATE_PATH, state)
            processed += 1
            await asyncio.sleep(send_delay)
            continue

        # 专辑消息
        if current_gid is None:
            current_gid = gid
            pending_album = [m]
        elif gid == current_gid:
            pending_album.append(m)
        else:
            # flush previous album
            if not dry_run:
                await forward_album_or_single(client, target, pending_album, state)
            last_id = pending_album[-1].id
            state["last_id"] = last_id
            save_json(STATE_PATH, state)
            processed += len(pending_album)
            pending_album = [m]
            current_gid = gid
        
        await asyncio.sleep(loop_delay)

    # flush tail pending album
    if pending_album:
        if not dry_run:
            await forward_album_or_single(client, target, pending_album, state)
        last_id = pending_album[-1].id
        state["last_id"] = last_id
        save_json(STATE_PATH, state)
        processed += len(pending_album)

    logging.info("完成。已处理: %s，最后ID=%s", processed, last_id)


def parse_args(argv: List[str]):
    import argparse

    p = argparse.ArgumentParser(description="将 Telegram 的“已保存消息”转发到指定群组，支持断点续传。")
    p.add_argument("--start-from", type=int, default=None, help="覆盖起始消息 ID（默认读取 state.json）")
    p.add_argument("--limit", type=int, default=None, help="本次最多转发 N 条消息")
    p.add_argument("--dry-run", action="store_true", help="仅模拟运行：不发送，也不更新状态")
    p.add_argument("--config", type=str, default="config.json", help="配置文件路径（默认 config.json）")
    return p.parse_args(argv)


def main(argv: List[str]):
    args = parse_args(argv)
    cfg = load_config(args.config)

    logging.basicConfig(
        level=getattr(logging, (cfg.get("log_level") or "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    # 尽量使用 UTF-8 输出，避免中文乱码（在部分 Windows 终端上仍依赖终端编码设置）
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    try:
        asyncio.run(run_forward(cfg, start_from_id=args.start_from, limit=args.limit, dry_run=args.dry_run))
    except RuntimeError:
        loop = asyncio.get_event_loop()
        loop.run_until_complete(run_forward(cfg, start_from_id=args.start_from, limit=args.limit, dry_run=args.dry_run))


if __name__ == "__main__":
    main(sys.argv[1:])
