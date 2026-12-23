from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from tgwatch_cli import config


class TestConfig(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old_env = os.environ.get("TGWATCH_HOME")
        os.environ["TGWATCH_HOME"] = str(Path(self.tmp.name) / "data")

    def tearDown(self) -> None:
        if self.old_env is None:
            os.environ.pop("TGWATCH_HOME", None)
        else:
            os.environ["TGWATCH_HOME"] = self.old_env
        self.tmp.cleanup()

    def test_save_load_and_permissions(self) -> None:
        cfg = config.default_config()
        cfg["telegram"]["api_id"] = 12345
        cfg["telegram"]["api_hash"] = "secret_hash"
        cfg["notify"]["webhook"]["url"] = "https://push.example.com/hook/supersecret"
        cfg["notify"]["webhook"]["bearer_token"] = "tok123"
        config.save_config(cfg)

        data_dir = config.get_data_dir()
        cfg_file = config.config_path()
        self.assertEqual(stat.S_IMODE(os.stat(data_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(cfg_file).st_mode), 0o600)

        loaded = config.load_config(allow_missing=False)
        self.assertEqual(loaded["telegram"]["api_id"], 12345)

        redacted = config.redact_config(loaded)
        self.assertEqual(redacted["telegram"]["api_hash"], config.REDACTED)
        self.assertEqual(redacted["notify"]["webhook"]["url"], config.REDACTED)
        self.assertEqual(redacted["notify"]["webhook"]["bearer_token"], config.REDACTED)

    def test_normalize_rule_and_strict_validation(self) -> None:
        rule = config.normalize_rule(
            {
                "name": "羊毛",
                "chats": ["https://t.me/my_deals", "https://t.me/c/99887766/12", "-1001234567890", "other_chan"],
                "regex": [r"\$\d+/年"],
                "keywords": ["特价", "特价"],
                "actions": ["webhook", "tg"],
            }
        )
        self.assertEqual(rule["chats"], ["@my_deals", -10099887766, -1001234567890, "@other_chan"])
        self.assertEqual(rule["keywords"], ["特价"])
        self.assertEqual(rule["actions"], ["webhook", "tg_saved"])
        self.assertEqual(rule["match_mode"], "all")
        self.assertEqual(rule["cooldown_sec"], 0)

        # 确定性 ID：同样名称+频道在手写配置缺 ID 时重载保持一致
        rule_again = config.normalize_rule(
            {
                "name": "羊毛",
                "chats": ["https://t.me/my_deals", "https://t.me/c/99887766/12", "-1001234567890", "other_chan"],
            }
        )
        self.assertEqual(rule["id"], rule_again["id"])

        # 拒绝 * 通配符与正数用户 ID
        with self.assertRaises(config.ConfigError):
            config.normalize_rule({"name": "bad_star", "chats": ["*"]})
        with self.assertRaises(config.ConfigError):
            config.normalize_rule({"name": "bad_uid", "chats": [777000]})

        # 拒绝非 bool 的布尔字符串 "false"
        with self.assertRaises(config.ConfigError):
            config.normalize_rule({"name": "bad_bool", "chats": ["@chan"], "enabled": "false"})

        # 拒绝空 actions
        with self.assertRaises(config.ConfigError):
            config.normalize_rule({"name": "no_act", "chats": ["@chan"], "actions": []})

        # 拒绝非法正则
        with self.assertRaises(config.ConfigError):
            config.normalize_rule({"name": "bad_re", "chats": ["@a"], "regex": ["[unclosed"]})

        # 拒绝超 4000 字符上限的 webhook max_chars
        bad_cfg = config.default_config()
        bad_cfg["notify"]["webhook"]["max_chars"] = 5000
        with self.assertRaises(config.ConfigError):
            config.save_config(bad_cfg)

    def test_corrupt_config_backup(self) -> None:
        config.ensure_data_dir()
        config.config_path().write_text("{broken json", encoding="utf-8")
        with self.assertRaises(config.ConfigError):
            config.load_config(allow_missing=False)
        backups = list(config.get_data_dir().glob("config.json.bak.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(stat.S_IMODE(os.stat(backups[0]).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
