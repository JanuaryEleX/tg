# Telegram 已保存消息转发脚本（简版）

[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE) [![Stars](https://img.shields.io/github/stars/JanuaryEleX/tg.svg)](https://github.com/JanuaryEleX/tg/stargazers) [![Issues](https://img.shields.io/github/issues/JanuaryEleX/tg.svg)](https://github.com/JanuaryEleX/tg/issues)

把 Telegram 的“已保存消息”按顺序转发到指定群组，支持断点续传，并自动处理限速（Flood/慢速模式）。

## 快速开始
- 安装依赖：`pip install telethon pysocks`
- 准备配置：复制 `config.example.json` 为 `config.json`，填写你的 `api_id`、`api_hash`、`phone_number`、`target_group`。
- 运行脚本：`python forward_saved_to_group.py`

常用参数：
- `--limit N` 本次最多转发 N 条（先小批量测试推荐 10/20）。
- `--start-from ID` 从指定消息 ID 开始。
- `--dry-run` 仅模拟（不发送、不更新状态）。

## 配置示例（config.json）
```
{
  "api_id": 123456,
  "api_hash": "0123456789abcdef0123456789abcdef",
  "phone_number": "+8613000000000",
  "target_group": "@your_group_username",
  "session_file": "session_name",
  "send_interval_seconds": 1.0,
  "proxy": { "enabled": false, "protocol": "socks5", "address": "127.0.0.1", "port": 7890 }
}
```

## 使用示例
```
# 小批量试跑 20 条
python forward_saved_to_group.py --limit 20

# 从指定 ID 开始
python forward_saved_to_group.py --start-from 5000

# 仅模拟（不发送/不更新）
python forward_saved_to_group.py --dry-run
```

## 断点续传与限速
- 进度保存在 `state.json` 的 `last_id`；成功发送后推进。
- 触发限速会写入 `wait_until` 并自动等待，到点继续；重启也会先等待再继续。
- 群有慢速模式（如 30 秒/条）时，将 `send_interval_seconds` 设为同等或更大。

## 代理与编码
- 如需代理，在 `config.json` 的 `proxy` 中启用并配置（`protocol` 与端口协议一致，常见 `socks5`）。
- Windows 如中文日志乱码：执行 `chcp 65001` 或设置 `PYTHONIOENCODING=utf-8`。

## 安全与提交
- `.gitignore` 已忽略 `config.json`、`state.json`、`*.session` 等本地文件。
- 仅提交 `forward_saved_to_group.py`、`config.example.json`、`README.md` 等公共文件。

## 目录
- `forward_saved_to_group.py` 主脚本
- `config.example.json` 示例配置
- `.gitignore` 忽略文件配置

