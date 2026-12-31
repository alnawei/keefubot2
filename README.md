# keefufuboot（多 Bot 统一客服框架）

基于 `python-telegram-bot 21.3` + `SQLAlchemy 2.0` 的单进程多 Bot Telegram 客服框架：

- **单进程 / 单 systemd 守护进程** 同时托管多个独立 Bot 实例（Bot1 / Bot2 / Bot3 及未来扩展 Bot4+）。
- **严格隔离**：每个 Bot 拥有独立 Token、独立后台管理群（Forum Topic）、独立 SQLite 数据库、独立持久化队列、独立 `PicklePersistence` 与独立 `[bot_id]` 日志标识；单 Bot 故障不牵连其他 Bot。
- **全局统一过滤**：唯一一份 [config/common/filters.yaml](config/common/filters.yaml) 统一管理广告过滤（精确/包含/正则、文本/Caption、相册整组拦截，默认静默丢弃）、敏感词、刷屏、黑名单、无意义寒暄引导、频控与可选人机验证（默认关闭）。
- **插件化业务扩展**：`kf_bots/bots/bot1` 与 `kf_bots/bots/bot2` 保留各自独立菜单、报价与回调；Bot3 零代码复用 `bot1` 插件。

## 快速开始

```bash
# 1. 创建虚拟环境并安装依赖
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. 配置密钥与实例参数
cp config/.env.example .env
# 编辑 .env 填入 BOT1_TOKEN / BOT2_TOKEN / BOT3_TOKEN
# 编辑 config/instances/bot{1,2,3}.yaml 填入各自独立的 admin_group_id 与 admin_user_ids

# 3. 启动前配置校验与 Telegram 群权限预检
.venv/bin/python main.py --check-config
.venv/bin/python scripts/sandbox_preflight.py --active-write-test

# 4. 运行主程序（或使用 deploy/keefufuboot.service 注册 systemd 守护进程）
.venv/bin/python main.py
```

## 常用脚本与测试

```bash
# 运行全量自动化测试
.venv/bin/python -m unittest discover -s tests -v

# 旧数据只读备份与 WAL 安全迁移（不修改原文件）
.venv/bin/python scripts/migrate_legacy_data.py migrate \
  --bot-id bot1 \
  --business-db /path/to/old/db.sqlite3 \
  --pickle /path/to/old/interactive-bot.pickle
```
