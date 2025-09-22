# 快速开始

这个脚本把你 Telegram 的“已保存消息”顺序转发到你指定的群组，支持断点续传。

## 1. 安装
- Python 3.8+
- 安装依赖：
  - `pip install telethon pysocks`
## 2. 获取 Telegram API 信息
- 打开 `https://my.telegram.org` → 使用你的账号登录。
- 进入 `API Development Tools` 创建应用，获得 `api_id` 和 `api_hash`。

## 3. 准备配置（config.json）
把下面内容保存为同目录的 `config.json` 并按需修改：

```
{
  "api_id": 123456,
  "api_hash": "0123456789abcdef0123456789abcdef",
  "phone_number": "+86你的手机号",
  "target_group": "@你的群用户名或邀请链接",
  "session_file": "session_name",
  "send_interval_seconds": 1.0,
  "proxy": { "enabled": false, "protocol": "socks5", "address": "127.0.0.1", "port": 7890 }
}
```

小贴士：
- 目标群最好用 `@群用户名` 或邀请链接；数字 ID 解析不到时会报错。
- 如果用代理，请把 `protocol` 与端口真实协议匹配（常见：`socks5` 或 `http`）。
- 由于我在测试的时候一直连不上代理，所以直接使用带有翻墙的网络更简单？（比如clash的“允许来自局域网的连接”）

## 4. 运行
- 直接运行：`python forward_saved_to_group.py`
- 首次会在终端让你登录（验证码/两步验证）。
- 脚本会从你的“已保存消息”最旧未处理的位置开始往群里发。

## 5. 常用命令
- 先少量试跑：`python forward_saved_to_group.py --limit 20`
- 指定起点：`python forward_saved_to_group.py --start-from 5000`
- 仅模拟：`python forward_saved_to_group.py --dry-run`

## 6. 断点续传
- 进度保存在 `state.json`：`last_id` 是已处理到的最后消息。
- 碰到限速会写入 `wait_until`，到时间自动继续；重启也会等。

## 7. 被限速怎么办？
- 日志会提示“需等待 N 秒（直到 T）”，耐心等即可。
- 调大 `send_interval_seconds`（比如 2~5 秒）。
- 群开了“慢速模式”，就把 `send_interval_seconds` 设为相同秒数或更大。

## 8. 编码与日志
- Windows 控制台中文乱码：先执行 `chcp 65001`，或设 `PYTHONIOENCODING=utf-8`。

## 9. 目录里有什么
- `forward_saved_to_group.py`：主脚本。
- `config.json`：配置文件。
- `state.json`：进度与限速等待。
- `proxy_check.py`：网络/代理自检。

就这些！能跑起来再慢慢调细节即可。

