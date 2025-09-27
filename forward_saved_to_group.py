import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from threading import Event
from typing import Any, Dict, List, Optional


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
    if proto in ("http", "https"):
        return (socks.HTTP, host, port, True)
    logging.warning("未识别的代理协议 %s，已自动回退为 SOCKS5", proto)
    return (socks.SOCKS5, host, port, True)


def ensure_state_structure(state: Dict[str, Any]) -> Dict[str, Any]:
    migrated = False
    if not isinstance(state, dict):
        state = {}
        migrated = True
    sources = state.get("sources")
    if not isinstance(sources, dict):
        sources = {}
        legacy_last = state.pop("last_id", None)
        legacy_wait = state.pop("wait_until", None)
        if legacy_last is not None or legacy_wait is not None:
            entry: Dict[str, Any] = {}
            if legacy_last is not None:
                entry["last_id"] = legacy_last
            if legacy_wait is not None:
                entry["wait_until"] = legacy_wait
            sources["self"] = entry
        state["sources"] = sources
        migrated = True
    if migrated:
        save_json(STATE_PATH, state)
    return state


def derive_source_key(source: Any) -> str:
    from telethon.utils import get_peer_id

    if isinstance(source, str) and source == "me":
        return "self"
    try:
        return str(get_peer_id(source))
    except Exception:
        return str(source)


async def resolve_entity(client, peer_config: Any, role_name: str, allow_self: bool = False) -> Any:
    from telethon.utils import get_peer_id

    if peer_config is None:
        if allow_self:
            return "me"
        raise ValueError(f"config.json 中必须提供 {role_name}")

    if isinstance(peer_config, str):
        normalized = peer_config.strip()
        lowered = normalized.lower()
        if allow_self and lowered in {"me", "self", "saved", "saved_messages", "收藏", "savedmessage"}:
            return "me"
        if normalized.lstrip("-").isdigit():
            peer_config = int(normalized)
        else:
            return await client.get_entity(normalized)

    if isinstance(peer_config, int):
        async for dialog in client.iter_dialogs():
            try:
                if get_peer_id(dialog.entity) == int(peer_config):
                    return dialog.entity
            except Exception:
                continue
        raise RuntimeError(f"无法通过数值 ID 找到 {role_name}，请改用用户名或邀请链接配置")

    raise ValueError(f"config.json 中 {role_name} 的类型暂不支持：{type(peer_config).__name__}")


def is_service_message(msg) -> bool:
    from telethon.tl.types import MessageService

    return isinstance(msg, MessageService)


async def forward_album_or_single(
    client,
    target,
    items: List[Any],
    state_root: Dict[str, Any],
    source_key: str,
    from_peer: Any,
    stop_event: Optional[Event] = None,
    resume_enabled: bool = True,
) -> None:
    from telethon.errors import FloodWaitError, RPCError
    from telethon.errors.rpcerrorlist import MessageIdInvalidError, SlowModeWaitError

    if not items:
        return

    if stop_event and stop_event.is_set():
        logging.info("检测到停止请求，当前消息批次已取消")
        return

    ids = [m.id for m in items]
    sources = state_root.setdefault("sources", {})
    source_state = sources.setdefault(source_key, {})

    def persist():
        if resume_enabled:
            save_json(STATE_PATH, state_root)

    try:
        await client.forward_messages(entity=target, messages=ids, from_peer=from_peer)
        return
    except (FloodWaitError, SlowModeWaitError) as e:
        wait = int(getattr(e, "seconds", 5)) + 1
        wait_until = int(time.time()) + wait
        source_state["wait_until"] = wait_until
        persist()
        logging.warning("命中 Telegram 频控，需等待 %s 秒（至 %s）", wait, wait_until)
        await asyncio.sleep(wait)
        source_state.pop("wait_until", None)
        write_state()
        await client.forward_messages(entity=target, messages=ids, from_peer=from_peer)
    except MessageIdInvalidError:
        logging.info("批量转发失败，改为逐条转发当前消息组")
        for mid in ids:
            await client.forward_messages(entity=target, messages=mid, from_peer=from_peer)
    except RPCError as e:
        logging.warning("遇到 RPCError %s，60 秒后重试一次", e.__class__.__name__)
        await asyncio.sleep(60)
        await client.forward_messages(entity=target, messages=ids, from_peer=from_peer)


async def run_forward(
    cfg: dict,
    start_from_id: Optional[int] = None,
    limit: Optional[int] = None,
    dry_run: bool = False,
    stop_event: Optional[Event] = None,
):
    from telethon import TelegramClient
    from telethon.utils import get_display_name

    api_id = int(cfg["api_id"])  # type: ignore
    api_hash = str(cfg["api_hash"])  # type: ignore
    session_file = cfg.get("session_file", "session")
    timeout = int(cfg.get("timeout_seconds", 30))
    retries = int(cfg.get("connection_retries", 5))
    use_ipv6 = bool(cfg.get("use_ipv6", False))
    resume_enabled = bool(cfg.get("resume_enabled", True))

    proxy = None
    if (cfg.get("proxy", {}) or {}).get("enabled", False):
        try:
            proxy = build_proxy(cfg)
        except Exception as e:
            logging.warning("代理配置解析失败：%s", e)

    log_level = (cfg.get("log_level") or "INFO").upper()
    logging.getLogger().setLevel(getattr(logging, log_level, logging.INFO))

    if proxy:
        proxy_cfg = cfg.get("proxy", {}) or {}
        logging.info(
            "使用代理 %s:%s（协议：%s）",
            proxy_cfg.get("address"),
            proxy_cfg.get("port"),
            proxy_cfg.get("protocol"),
        )

    client = TelegramClient(
        session_file,
        api_id,
        api_hash,
        proxy=proxy,
        connection_retries=retries,
        timeout=timeout,
        use_ipv6=use_ipv6,
    )

    if resume_enabled:
        state_root = ensure_state_structure(load_json(STATE_PATH, {}))
    else:
        state_root = {"sources": {}}

    def write_state():
        if resume_enabled:
            save_json(STATE_PATH, state_root)

    await client.start(phone=cfg.get("phone_number"))

    source_cfg = cfg.get("source_peer")
    target_cfg = cfg.get("target_peer")
    if target_cfg is None:
        target_cfg = cfg.get("target_group")

    source_entity = await resolve_entity(client, source_cfg, "source_peer", allow_self=True)
    target_entity = await resolve_entity(client, target_cfg, "target_peer", allow_self=True)
    from_peer = source_entity

    if isinstance(source_entity, str) and source_entity == "me":
        source_iter = "me"
        source_name = "收藏夹 / 已保存消息"
    else:
        source_iter = source_entity
        source_name = get_display_name(source_entity) or getattr(source_entity, "title", str(source_entity))

    if isinstance(target_entity, str) and target_entity == "me":
        target_name = "收藏夹 / 已保存消息"
    else:
        target_name = get_display_name(target_entity) or getattr(target_entity, "title", str(target_entity))

    logging.info("已解析来源：%s", source_name)
    logging.info("已解析目标：%s", target_name)

    source_key = derive_source_key(source_entity)
    source_state = state_root.setdefault("sources", {}).setdefault(source_key, {})

    def should_stop() -> bool:
        return bool(stop_event and stop_event.is_set())

    if should_stop():
        logging.info("检测到停止请求，已终止转发流程")
        return

    if start_from_id is not None:
        last_id = int(start_from_id)
    elif resume_enabled:
        last_id = int(source_state.get("last_id", 0) or 0)
    else:
        last_id = 0

    processed = 0
    pending_album: List[Any] = []
    current_gid = None

    send_delay = float(cfg.get("send_interval_seconds", 1.0))
    loop_delay = float(cfg.get("loop_delay_seconds", 0.2))

    wait_until = int(source_state.get("wait_until", 0) or 0) if resume_enabled else 0
    now = int(time.time())
    if wait_until > now:
        remain = wait_until - now
        if should_stop():
            logging.info("检测到停止请求，跳过剩余限流等待")
            return
        logging.warning("检测到未完成的限流等待，继续等待 %s 秒", remain)
        await asyncio.sleep(remain)
        if should_stop():
            logging.info("检测到停止请求，已终止转发流程")
            return
        source_state.pop("wait_until", None)
        write_state()

    if limit == 0:
        limit = None

    forward_oldest = bool(cfg.get("forward_oldest_first", True))
    if forward_oldest:
        fetch_kwargs = {
            "reverse": True,
            "min_id": last_id,
        }
    else:
        fetch_kwargs = {
            "reverse": False,
        }
        if last_id > 0:
            fetch_kwargs["max_id"] = last_id

    async for m in client.iter_messages(source_iter, **fetch_kwargs):
        if should_stop():
            logging.info("检测到停止请求，正在安全退出循环")
            break
        if limit is not None and processed >= limit:
            break

        if is_service_message(m):
            if pending_album:
                if not dry_run:
                    await forward_album_or_single(
                        client,
                        target_entity,
                        pending_album,
                        state_root,
                        source_key,
                        from_peer,
                        stop_event,
                        resume_enabled,
                    )
                if should_stop():
                    logging.info("检测到停止请求，已提前结束转发")
                    break
                last_id = pending_album[-1].id
                source_state["last_id"] = last_id
                write_state()
                processed += len(pending_album)
                pending_album = []
                current_gid = None
            continue

        gid = getattr(m, "grouped_id", None)

        if gid is None:
            if pending_album:
                if not dry_run:
                    await forward_album_or_single(
                        client,
                        target_entity,
                        pending_album,
                        state_root,
                        source_key,
                        from_peer,
                        stop_event,
                        resume_enabled,
                    )
                if should_stop():
                    logging.info("检测到停止请求，已提前结束转发")
                    break
                last_id = pending_album[-1].id
                source_state["last_id"] = last_id
                write_state()
                processed += len(pending_album)
                pending_album = []
                current_gid = None

            if not dry_run:
                await forward_album_or_single(
                    client,
                    target_entity,
                    [m],
                    state_root,
                    source_key,
                    from_peer,
                    stop_event,
                    resume_enabled,
                )
            last_id = m.id
            source_state["last_id"] = last_id
            write_state()
            processed += 1
            if should_stop():
                logging.info("检测到停止请求，已终止转发流程")
                break
            await asyncio.sleep(send_delay)
            continue

        if current_gid is None:
            current_gid = gid
            pending_album = [m]
        elif gid == current_gid:
            pending_album.append(m)
        else:
            if pending_album:
                if not dry_run:
                    await forward_album_or_single(
                        client,
                        target_entity,
                        pending_album,
                        state_root,
                        source_key,
                        from_peer,
                        stop_event,
                        resume_enabled,
                    )
                if should_stop():
                    logging.info("检测到停止请求，已提前结束转发")
                    break
                last_id = pending_album[-1].id
                source_state["last_id"] = last_id
                write_state()
                processed += len(pending_album)
            pending_album = [m]
            current_gid = gid

        if should_stop():
            logging.info("检测到停止请求，准备结束循环")
            break
        await asyncio.sleep(loop_delay)

    if pending_album:
        if should_stop():
            logging.info("检测到停止请求，剩余专辑未再转发")
        else:
            if not dry_run:
                await forward_album_or_single(
                    client,
                    target_entity,
                    pending_album,
                    state_root,
                    source_key,
                    from_peer,
                    stop_event,
                    resume_enabled,
                )
            last_id = pending_album[-1].id
            source_state["last_id"] = last_id
            write_state()
            processed += len(pending_album)

    logging.info("完成。已处理 %s 条消息，最近 ID=%s", processed, last_id)


def parse_args(argv: List[str]):
    import argparse

    p = argparse.ArgumentParser(description="将 Telegram 的消息从来源对话转发到目标对话，支持限流与断点续传")
    p.add_argument("--start-from", type=int, default=None, help="从指定消息 ID 开始转发，默认读取 state.json")
    p.add_argument("--limit", type=int, default=None, help="仅转发指定数量的消息")
    p.add_argument("--dry-run", action="store_true", help="模拟运行，不真正转发也不写入状态")
    p.add_argument("--config", type=str, default="config.json", help="配置文件路径，默认 config.json")
    return p.parse_args(argv)


def main(argv: List[str]):
    args = parse_args(argv)
    cfg = load_config(args.config)

    logging.basicConfig(
        level=getattr(logging, (cfg.get("log_level") or "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    try:
        asyncio.run(
            run_forward(
                cfg,
                start_from_id=args.start_from,
                limit=args.limit,
                dry_run=args.dry_run,
            )
        )
    except RuntimeError:
        loop = asyncio.get_event_loop()
        loop.run_until_complete(
            run_forward(
                cfg,
                start_from_id=args.start_from,
                limit=args.limit,
                dry_run=args.dry_run,
            )
        )


if __name__ == "__main__":
    main(sys.argv[1:])







