"""Tests for YAML + .env config loading and strict pre-startup validation."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

import yaml

from kf_bots.common.config_loader import ConfigValidationError, load_system_config
from main import main as cli_main

PROJECT_ROOT = Path(__file__).resolve().parent.parent

VALID_ENV = {
    "BOT1_TOKEN": "111111111:AAABBBCCC_BOT1_TOKEN",
    "BOT2_TOKEN": "222222222:AAABBBCCC_BOT2_TOKEN",
    "BOT3_TOKEN": "333333333:AAABBBCCC_BOT3_TOKEN",
}


class TestConfigLoader(unittest.TestCase):
    def _copy_config_to_temp(self) -> Path:
        tmp = Path(tempfile.mkdtemp(prefix="kf_cfg_test_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        shutil.copytree(PROJECT_ROOT / "config", tmp / "config")
        return tmp

    def test_load_repo_configs_valid(self) -> None:
        cfg = load_system_config(
            project_root=PROJECT_ROOT,
            env_override=VALID_ENV,
            known_plugins=("bot1", "bot2", "bot3"),
        )
        self.assertEqual(len(cfg.instances), 3)
        by_id = {inst.id: inst for inst in cfg.instances}

        self.assertEqual(by_id["bot1"].plugin, "bot1")
        self.assertEqual(by_id["bot2"].plugin, "bot2")
        self.assertEqual(by_id["bot3"].plugin, "bot3")

        self.assertEqual(
            len({inst.admin_group_id for inst in cfg.instances}),
            3,
        )
        self.assertEqual(
            len({inst.data_dir for inst in cfg.instances}),
            3,
        )
        self.assertEqual(
            len({inst.business_db_path for inst in cfg.instances}),
            3,
        )
        self.assertEqual(cfg.global_filters.ad_filter.action, "silent_drop")
        self.assertEqual(cfg.global_filters.greeting_guard.action, "reply_and_drop")
        self.assertIn("快搜百万", cfg.global_filters.ad_filter.contains_words)

    def test_reject_per_bot_filter_override_in_instance_yaml(self) -> None:
        tmp = self._copy_config_to_temp()
        bot1_yaml = tmp / "config" / "instances" / "bot1.yaml"
        data = yaml.safe_load(bot1_yaml.read_text(encoding="utf-8"))
        data["filters"] = {"ad_filter": {"enabled": False}}
        bot1_yaml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

        with self.assertRaises(ConfigValidationError) as ctx:
            load_system_config(project_root=tmp, env_override=VALID_ENV)
        self.assertIn("禁止配置过滤规则字段", str(ctx.exception))

    def test_reject_plaintext_token_in_instance_yaml(self) -> None:
        tmp = self._copy_config_to_temp()
        bot2_yaml = tmp / "config" / "instances" / "bot2.yaml"
        data = yaml.safe_load(bot2_yaml.read_text(encoding="utf-8"))
        data["bot_token"] = "999999:PLAINTEXT_SECRET"
        bot2_yaml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

        with self.assertRaises(ConfigValidationError) as ctx:
            load_system_config(project_root=tmp, env_override=VALID_ENV)
        self.assertIn("禁止明文写入", str(ctx.exception))

    def test_reject_duplicate_bot_token(self) -> None:
        dup_env = dict(VALID_ENV)
        dup_env["BOT3_TOKEN"] = dup_env["BOT1_TOKEN"]
        with self.assertRaises(ConfigValidationError) as ctx:
            load_system_config(project_root=PROJECT_ROOT, env_override=dup_env)
        self.assertIn("重复的 Bot Token", str(ctx.exception))

    def test_reject_duplicate_admin_group_id(self) -> None:
        tmp = self._copy_config_to_temp()
        bot3_yaml = tmp / "config" / "instances" / "bot3.yaml"
        data = yaml.safe_load(bot3_yaml.read_text(encoding="utf-8"))
        data["admin_group_id"] = -1001000000001  # Same as bot1
        bot3_yaml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

        with self.assertRaises(ConfigValidationError) as ctx:
            load_system_config(project_root=tmp, env_override=VALID_ENV)
        self.assertIn("重复的 admin_group_id", str(ctx.exception))

    def test_reject_invalid_regex_in_global_filters(self) -> None:
        tmp = self._copy_config_to_temp()
        filters_yaml = tmp / "config" / "common" / "filters.yaml"
        data = yaml.safe_load(filters_yaml.read_text(encoding="utf-8"))
        data["ad_filter"]["regex_patterns"] = ["[invalid_unclosed_group"]
        filters_yaml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

        with self.assertRaises(ConfigValidationError) as ctx:
            load_system_config(project_root=tmp, env_override=VALID_ENV)
        self.assertIn("正则语法错误", str(ctx.exception))

    def test_reject_missing_token_env(self) -> None:
        incomplete_env = {"BOT1_TOKEN": VALID_ENV["BOT1_TOKEN"], "BOT2_TOKEN": VALID_ENV["BOT2_TOKEN"]}
        with self.assertRaises(ConfigValidationError) as ctx:
            load_system_config(project_root=PROJECT_ROOT, env_override=incomplete_env)
        self.assertIn("BOT3_TOKEN", str(ctx.exception))

    def test_cli_check_config_with_env_file(self) -> None:
        tmp = self._copy_config_to_temp()
        (tmp / ".env").write_text(
            "\n".join(f"{k}={v}" for k, v in VALID_ENV.items()) + "\n",
            encoding="utf-8",
        )
        rc = cli_main(["--project-root", str(tmp), "--check-config"])
        self.assertEqual(rc, 0)

    def test_load_env_from_config_dir_fallback(self) -> None:
        tmp = self._copy_config_to_temp()
        (tmp / "config" / ".env").write_text(
            "\n".join(f"{k}={v}" for k, v in VALID_ENV.items()) + "\n",
            encoding="utf-8",
        )
        cfg = load_system_config(project_root=tmp, known_plugins=("bot1", "bot2", "bot3"))
        self.assertEqual(len(cfg.instances), 3)
        self.assertEqual(cfg.get_instance("bot1").bot_token, VALID_ENV["BOT1_TOKEN"])


if __name__ == "__main__":
    unittest.main()
