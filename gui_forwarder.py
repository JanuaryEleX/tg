"""简单的图形界面，支持在收藏夹、群组与频道之间互相转发，并可直接编辑配置文件。"""
import asyncio
import json
import logging
import threading
from pathlib import Path
from queue import Empty, Queue
from typing import Optional

import tkinter as tk
from tkinter import filedialog, messagebox
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText

from forward_saved_to_group import load_config, run_forward


class QueueLoggingHandler(logging.Handler):
    """将日志写入队列，供主线程轮询刷新。"""

    def __init__(self, queue: Queue):
        super().__init__()
        self.queue = queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
        except Exception:
            return
        try:
            self.queue.put_nowait(message)
        except Exception:
            pass


class ForwarderApp:
    MODES = {
        "收藏夹 / 已保存消息": "saved",
        "自定义输入（用户名 / 链接 / ID）": "custom",
    }
    ORDER_CHOICES = {
        "顺序转发（最旧 → 最新）": True,
        "倒序转发（最新 → 最旧）": False,
    }
    LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
    PROXY_PROTOCOLS = ["socks5", "http", "https"]

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Telegram 转发助手")
        self.root.geometry("880x720")

        self.log_queue: Queue = Queue()
        self.log_handler = QueueLoggingHandler(self.log_queue)
        self.log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logging.getLogger().addHandler(self.log_handler)
        logging.getLogger().setLevel(logging.INFO)

        default_config = "config.json" if Path("config.json").exists() else ""
        self.config_path = tk.StringVar(value=default_config)

        # Telegram 配置字段
        self.api_id_var = tk.StringVar()
        self.api_hash_var = tk.StringVar()
        self.phone_var = tk.StringVar()
        self.session_var = tk.StringVar(value="session")
        self.send_interval_var = tk.StringVar(value="1.0")
        self.loop_delay_var = tk.StringVar(value="0.2")
        self.timeout_var = tk.StringVar(value="30")
        self.retries_var = tk.StringVar(value="5")
        self.use_ipv6_var = tk.BooleanVar(value=False)
        self.log_level_var = tk.StringVar(value="INFO")

        # Proxy
        self.proxy_enabled_var = tk.BooleanVar(value=False)
        self.proxy_protocol_var = tk.StringVar(value="socks5")
        self.proxy_address_var = tk.StringVar(value="127.0.0.1")
        self.proxy_port_var = tk.StringVar(value="7890")

        # 来源 / 目标
        default_mode_label = next(iter(self.MODES.keys()))
        self.source_mode = tk.StringVar(value=default_mode_label)
        self.target_mode = tk.StringVar(value=default_mode_label)
        self.source_custom = tk.StringVar()
        self.target_custom = tk.StringVar()

        # 执行相关
        self.order_var = tk.StringVar(value=next(iter(self.ORDER_CHOICES.keys())))
        self.start_from = tk.StringVar()
        self.limit = tk.StringVar(value="0")
        self.resume_var = tk.BooleanVar(value=True)
        self.dry_run = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="当前状态：空闲")

        self.worker: Optional[threading.Thread] = None
        self.stop_event: Optional[threading.Event] = None

        self._build_layout()
        self.root.after(200, self._poll_log_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        if default_config:
            self._load_config_file(Path(default_config))

    # --- UI 构建 -----------------------------------------------------------------
    def _build_layout(self) -> None:
        padding = {"padx": 10, "pady": 6}

        # 配置文件行
        top_frame = ttk.Frame(self.root)
        top_frame.pack(fill=tk.X, **padding)

        ttk.Label(top_frame, text="配置文件路径：").grid(row=0, column=0, sticky=tk.W)
        cfg_entry = ttk.Entry(top_frame, textvariable=self.config_path, width=60)
        cfg_entry.grid(row=0, column=1, sticky=tk.W + tk.E)
        ttk.Button(top_frame, text="浏览", command=self._choose_config).grid(row=0, column=2, padx=6)
        ttk.Button(top_frame, text="保存配置", command=self._save_config_via_button).grid(row=0, column=3)
        top_frame.columnconfigure(1, weight=1)

        # Telegram 基础配置
        base_frame = ttk.LabelFrame(self.root, text="Telegram 参数")
        base_frame.pack(fill=tk.X, **padding)

        self._add_labeled_entry(base_frame, "API ID：", self.api_id_var, 0, 0)
        self._add_labeled_entry(base_frame, "API Hash：", self.api_hash_var, 0, 1, width=32)
        self._add_labeled_entry(base_frame, "手机号：", self.phone_var, 1, 0)
        self._add_labeled_entry(base_frame, "Session 文件名：", self.session_var, 1, 1)
        self._add_labeled_entry(base_frame, "发送间隔 (秒)：", self.send_interval_var, 2, 0)
        self._add_labeled_entry(base_frame, "循环延迟 (秒)：", self.loop_delay_var, 2, 1)
        self._add_labeled_entry(base_frame, "超时 (秒)：", self.timeout_var, 3, 0)
        self._add_labeled_entry(base_frame, "重试次数：", self.retries_var, 3, 1)

        ttk.Label(base_frame, text="日志级别：").grid(row=4, column=0, sticky=tk.W, pady=3)
        log_combo = ttk.Combobox(
            base_frame,
            textvariable=self.log_level_var,
            values=self.LOG_LEVELS,
            state="readonly",
            width=12,
        )
        log_combo.grid(row=4, column=1, sticky=tk.W)
        ttk.Checkbutton(base_frame, text="启用 IPv6", variable=self.use_ipv6_var).grid(row=4, column=0, sticky=tk.E, padx=6)

        for col in range(2):
            base_frame.columnconfigure(col, weight=1)

        # Proxy 配置
        proxy_frame = ttk.LabelFrame(self.root, text="代理设置")
        proxy_frame.pack(fill=tk.X, **padding)

        ttk.Checkbutton(proxy_frame, text="启用代理", variable=self.proxy_enabled_var).grid(row=0, column=0, sticky=tk.W)
        ttk.Label(proxy_frame, text="协议：").grid(row=0, column=1, sticky=tk.E)
        proto_combo = ttk.Combobox(
            proxy_frame,
            textvariable=self.proxy_protocol_var,
            values=self.PROXY_PROTOCOLS,
            state="readonly",
            width=10,
        )
        proto_combo.grid(row=0, column=2, sticky=tk.W)
        self._add_labeled_entry(proxy_frame, "主机：", self.proxy_address_var, 1, 0)
        self._add_labeled_entry(proxy_frame, "端口：", self.proxy_port_var, 1, 1)
        proxy_frame.columnconfigure(0, weight=1)
        proxy_frame.columnconfigure(1, weight=1)

        # 来源 / 目标 配置
        peer_frame = ttk.LabelFrame(self.root, text="来源与目标")
        peer_frame.pack(fill=tk.X, **padding)

        ttk.Label(peer_frame, text="来源对话：").grid(row=0, column=0, sticky=tk.W)
        self.source_combo = ttk.Combobox(
            peer_frame,
            textvariable=self.source_mode,
            values=list(self.MODES.keys()),
            state="readonly",
            width=30,
        )
        self.source_combo.grid(row=0, column=1, sticky=tk.W)
        self.source_combo.bind("<<ComboboxSelected>>", lambda _event: self._update_source_entry_state())
        self.source_entry = ttk.Entry(peer_frame, textvariable=self.source_custom, width=35, state=tk.DISABLED)
        self.source_entry.grid(row=0, column=2, sticky=tk.W)

        ttk.Label(peer_frame, text="目标对话：").grid(row=1, column=0, sticky=tk.W)
        self.target_combo = ttk.Combobox(
            peer_frame,
            textvariable=self.target_mode,
            values=list(self.MODES.keys()),
            state="readonly",
            width=30,
        )
        self.target_combo.grid(row=1, column=1, sticky=tk.W)
        self.target_combo.bind("<<ComboboxSelected>>", lambda _event: self._update_target_entry_state())
        self.target_entry = ttk.Entry(peer_frame, textvariable=self.target_custom, width=35, state=tk.DISABLED)
        self.target_entry.grid(row=1, column=2, sticky=tk.W)

        ttk.Label(peer_frame, text="转发顺序：").grid(row=2, column=0, sticky=tk.W)
        self.order_combo = ttk.Combobox(
            peer_frame,
            textvariable=self.order_var,
            values=list(self.ORDER_CHOICES.keys()),
            state="readonly",
            width=30,
        )
        self.order_combo.grid(row=2, column=1, sticky=tk.W)

        # 执行参数
        exec_frame = ttk.LabelFrame(self.root, text="执行参数")
        exec_frame.pack(fill=tk.X, **padding)

        self._add_labeled_entry(exec_frame, "起始消息 ID：", self.start_from, 0, 0)
        self._add_labeled_entry(exec_frame, "转发条数（0 表示全部）：", self.limit, 0, 1)
        ttk.Checkbutton(exec_frame, text="启用断点续传", variable=self.resume_var).grid(row=1, column=0, sticky=tk.W, pady=4)
        ttk.Checkbutton(exec_frame, text="仅模拟运行（不真正转发）", variable=self.dry_run).grid(row=1, column=1, sticky=tk.W, pady=4)

        exec_frame.columnconfigure(0, weight=1)
        exec_frame.columnconfigure(1, weight=1)

        # 按钮与日志
        btn_frame = ttk.Frame(self.root)
        btn_frame.pack(fill=tk.X, **padding)
        self.start_button = ttk.Button(btn_frame, text="开始转发", command=self._start_forwarding)
        self.start_button.pack(side=tk.LEFT)
        self.stop_button = ttk.Button(btn_frame, text="发送停止指令", command=self._stop_forwarding, state=tk.DISABLED)
        self.stop_button.pack(side=tk.LEFT, padx=8)
        ttk.Label(btn_frame, textvariable=self.status_var).pack(side=tk.RIGHT)

        text_frame = ttk.LabelFrame(self.root, text="日志输出")
        text_frame.pack(fill=tk.BOTH, expand=True, **padding)
        self.log_text = ScrolledText(text_frame, state=tk.DISABLED, wrap=tk.WORD, font=("Consolas", 10))
        self.log_text.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)

        self._update_source_entry_state()
        self._update_target_entry_state()

    def _add_labeled_entry(self, parent, label_text: str, variable: tk.Variable, row: int, column: int, width: int = 20) -> None:
        ttk.Label(parent, text=label_text).grid(row=row, column=column * 2, sticky=tk.W, pady=3)
        entry = ttk.Entry(parent, textvariable=variable, width=width)
        entry.grid(row=row, column=column * 2 + 1, sticky=tk.W, padx=4)

    # --- 配置加载 / 保存 -----------------------------------------------------------
    def _choose_config(self) -> None:
        path = filedialog.askopenfilename(
            title="选择配置文件",
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        self.config_path.set(path)
        self._load_config_file(Path(path))

    def _load_config_file(self, path: Path) -> None:
        try:
            cfg = load_config(str(path))
        except Exception as exc:
            messagebox.showerror("错误", f"读取配置失败：{exc}")
            return
        self._load_config_to_form(cfg)
        logging.info("已加载配置文件 %s", path)

    def _load_config_to_form(self, cfg: dict) -> None:
        self.api_id_var.set(str(cfg.get("api_id", "")))
        self.api_hash_var.set(cfg.get("api_hash", ""))
        self.phone_var.set(cfg.get("phone_number", ""))
        self.session_var.set(cfg.get("session_file", "session"))
        self.send_interval_var.set(str(cfg.get("send_interval_seconds", 1.0)))
        self.loop_delay_var.set(str(cfg.get("loop_delay_seconds", 0.2)))
        self.timeout_var.set(str(cfg.get("timeout_seconds", 30)))
        self.retries_var.set(str(cfg.get("connection_retries", 5)))
        self.use_ipv6_var.set(bool(cfg.get("use_ipv6", False)))
        self.log_level_var.set((cfg.get("log_level") or "INFO").upper())
        self.resume_var.set(bool(cfg.get("resume_enabled", True)))

        proxy_cfg = cfg.get("proxy", {}) or {}
        self.proxy_enabled_var.set(bool(proxy_cfg.get("enabled", False)))
        self.proxy_protocol_var.set((proxy_cfg.get("protocol") or "socks5").lower())
        self.proxy_address_var.set(proxy_cfg.get("address", "127.0.0.1"))
        self.proxy_port_var.set(str(proxy_cfg.get("port", 7890)))

        self._apply_peer_to_widgets(cfg.get("source_peer", "me"), self.source_mode, self.source_custom, self._update_source_entry_state)
        target_cfg = cfg.get("target_peer") or cfg.get("target_group", "me")
        self._apply_peer_to_widgets(target_cfg, self.target_mode, self.target_custom, self._update_target_entry_state)

        order_flag = cfg.get("forward_oldest_first", True)
        for label, value in self.ORDER_CHOICES.items():
            if value == order_flag:
                self.order_var.set(label)
                break

    def _apply_peer_to_widgets(self, peer_value, mode_var: tk.StringVar, entry_var: tk.StringVar, refresh_fn) -> None:
        if peer_value in (None, "me"):
            mode_var.set(self._label_for_mode("saved"))
            entry_var.set("")
        else:
            mode_var.set(self._label_for_mode("custom"))
            entry_var.set(str(peer_value))
        refresh_fn()

    def _save_config_via_button(self) -> None:
        try:
            order_flag = self.ORDER_CHOICES[self.order_var.get()]
            cfg = self._collect_config_from_form(order_flag)
            path = self._require_config_path()
            self._write_config(path, cfg)
            messagebox.showinfo("成功", f"配置已保存至 {path}")
        except ValueError as exc:
            messagebox.showerror("错误", str(exc))
        except OSError as exc:
            messagebox.showerror("错误", f"保存配置失败：{exc}")

    def _write_config(self, path: Path, cfg: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)

    # --- 任务执行 -----------------------------------------------------------------
    def _start_forwarding(self) -> None:
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("提示", "当前已有任务在运行，请先等待完成或发送停止指令。")
            return

        try:
            start_id = self._parse_optional_int(self.start_from.get().strip())
            limit = self._parse_optional_int(self.limit.get().strip())
            if limit is not None and limit < 0:
                raise ValueError("转发条数需为 0 或正整数。")
            order_flag = self.ORDER_CHOICES[self.order_var.get()]
            cfg = self._collect_config_from_form(order_flag)
            config_path = self._require_config_path()
            self._write_config(config_path, cfg)
        except ValueError as exc:
            messagebox.showerror("错误", str(exc))
            return
        except OSError as exc:
            messagebox.showerror("错误", f"保存配置失败：{exc}")
            return

        dry_run = self.dry_run.get()
        self.stop_event = threading.Event()
        self.worker = threading.Thread(
            target=self._run_worker,
            args=(cfg, start_id, limit, dry_run, self.stop_event),
            daemon=True,
        )
        self.worker.start()
        self.start_button.configure(state=tk.DISABLED)
        self.stop_button.configure(state=tk.NORMAL)
        self.status_var.set("当前状态：运行中")
        logging.info("已启动转发任务，配置文件：%s", config_path)

    def _run_worker(
        self,
        cfg: dict,
        start_id: Optional[int],
        limit: Optional[int],
        dry_run: bool,
        stop_event: threading.Event,
    ) -> None:
        try:
            self._run_async_task(cfg, start_id, limit, dry_run, stop_event)
            logging.info("任务已结束")
        except Exception as exc:
            logging.exception("任务执行失败：%s", exc)
        finally:
            self.root.after(0, self._on_worker_done)

    def _run_async_task(
        self,
        cfg: dict,
        start_id: Optional[int],
        limit: Optional[int],
        dry_run: bool,
        stop_event: threading.Event,
    ) -> None:
        async def runner() -> None:
            await run_forward(
                cfg,
                start_from_id=start_id,
                limit=limit,
                dry_run=dry_run,
                stop_event=stop_event,
            )

        try:
            asyncio.run(runner())
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(runner())
            loop.close()

    # --- 帮助方法 -----------------------------------------------------------------
    def _collect_config_from_form(self, order_flag: bool) -> dict:
        api_id = self._require_int(self.api_id_var.get(), "API ID")
        api_hash = self.api_hash_var.get().strip()
        if not api_hash:
            raise ValueError("API Hash 不能为空。")

        phone = self.phone_var.get().strip()
        if not phone:
            raise ValueError("手机号不能为空。")

        session_file = self.session_var.get().strip() or "session"
        send_interval = self._require_float(self.send_interval_var.get(), "发送间隔 (秒)", min_value=0.0)
        loop_delay = self._require_float(self.loop_delay_var.get(), "循环延迟 (秒)", min_value=0.0)
        timeout_seconds = self._require_int(self.timeout_var.get(), "超时 (秒)", min_value=1)
        connection_retries = self._require_int(self.retries_var.get(), "重试次数", min_value=0)
        log_level = (self.log_level_var.get().strip() or "INFO").upper()

        source_peer = self._resolve_peer_value(self.source_mode.get(), self.source_custom.get(), "来源对话")
        target_peer = self._resolve_peer_value(self.target_mode.get(), self.target_custom.get(), "目标对话")

        proxy_cfg = {
            "enabled": self.proxy_enabled_var.get(),
        }
        if proxy_cfg["enabled"]:
            proxy_cfg.update(
                {
                    "protocol": self.proxy_protocol_var.get().strip() or "socks5",
                    "address": self.proxy_address_var.get().strip() or "127.0.0.1",
                    "port": self._require_int(self.proxy_port_var.get(), "代理端口", min_value=1),
                }
            )
        else:
            proxy_cfg.update(
                {
                    "protocol": self.proxy_protocol_var.get().strip() or "socks5",
                    "address": self.proxy_address_var.get().strip() or "127.0.0.1",
                    "port": self._require_int(self.proxy_port_var.get(), "代理端口", min_value=1),
                }
            )

        cfg = {
            "api_id": api_id,
            "api_hash": api_hash,
            "phone_number": phone,
            "session_file": session_file,
            "send_interval_seconds": send_interval,
            "loop_delay_seconds": loop_delay,
            "timeout_seconds": timeout_seconds,
            "connection_retries": connection_retries,
            "use_ipv6": self.use_ipv6_var.get(),
            "log_level": log_level,
            "source_peer": source_peer,
            "target_peer": target_peer,
            "forward_oldest_first": order_flag,
            "resume_enabled": self.resume_var.get(),
            "proxy": proxy_cfg,
        }
        return cfg

    def _resolve_peer_value(self, mode_label: str, raw_value: str, role: str):
        code = self.MODES[mode_label]
        if code == "saved":
            return "me"
        raw = (raw_value or "").strip()
        if not raw:
            raise ValueError(f"{role}：请选择“自定义输入”后填写有效内容。")
        if raw.lstrip("-").isdigit():
            return int(raw)
        return raw

    def _update_source_entry_state(self) -> None:
        self._update_entry_state(self.source_mode, self.source_entry, self.source_custom)

    def _update_target_entry_state(self) -> None:
        self._update_entry_state(self.target_mode, self.target_entry, self.target_custom)

    def _update_entry_state(self, mode_var: tk.StringVar, entry_widget: ttk.Entry, entry_var: tk.StringVar) -> None:
        code = self.MODES[mode_var.get()]
        state = tk.NORMAL if code == "custom" else tk.DISABLED
        entry_widget.configure(state=state)
        if state == tk.DISABLED:
            entry_var.set("")

    def _label_for_mode(self, code: str) -> str:
        for label, value in self.MODES.items():
            if value == code:
                return label
        raise KeyError(code)

    def _require_config_path(self) -> Path:
        raw = self.config_path.get().strip()
        if not raw:
            raise ValueError("请先选择配置文件路径。")
        return Path(raw)

    def _require_int(self, raw: str, label: str, min_value: Optional[int] = None) -> int:
        try:
            value = int(raw)
        except Exception as exc:
            raise ValueError(f"{label} 需为整数。") from exc
        if min_value is not None and value < min_value:
            raise ValueError(f"{label} 需 ≥ {min_value}。")
        return value

    def _require_float(self, raw: str, label: str, min_value: Optional[float] = None) -> float:
        try:
            value = float(raw)
        except Exception as exc:
            raise ValueError(f"{label} 需为数字。") from exc
        if min_value is not None and value < min_value:
            raise ValueError(f"{label} 需 ≥ {min_value}。")
        return value

    def _parse_optional_int(self, raw: str) -> Optional[int]:
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError as exc:
            raise ValueError("请输入有效的整数数值。") from exc

    # --- 日志 & 线程状态 --------------------------------------------------------
    def _on_worker_done(self) -> None:
        self.worker = None
        self.stop_event = None
        self.start_button.configure(state=tk.NORMAL)
        self.stop_button.configure(state=tk.DISABLED)
        self.status_var.set("当前状态：空闲")

    def _poll_log_queue(self) -> None:
        try:
            while True:
                message = self.log_queue.get_nowait()
                self.log_text.configure(state=tk.NORMAL)
                self.log_text.insert(tk.END, message + "\n")
                self.log_text.see(tk.END)
                self.log_text.configure(state=tk.DISABLED)
        except Empty:
            pass
        finally:
            self.root.after(200, self._poll_log_queue)

    def _stop_forwarding(self) -> None:
        if not self.stop_event:
            messagebox.showinfo("提示", "当前没有运行中的任务。")
            return
        if self.stop_event.is_set():
            messagebox.showinfo("提示", "停止指令已发送，请稍候。")
            return
        self.stop_event.set()
        logging.info("已发送停止指令，等待后台任务安全退出。")

    def _on_close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno("确认退出", "任务仍在运行，确认发送停止指令并退出？"):
                return
            if self.stop_event and not self.stop_event.is_set():
                self.stop_event.set()
        logging.getLogger().removeHandler(self.log_handler)
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    app = ForwarderApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
