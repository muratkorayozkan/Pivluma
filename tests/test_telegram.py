import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QWidget

from pivluma.telegram import KEY, Telegram, paired_chat, pairing_link, result_status


class TelegramTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_pairing_requires_matching_code_in_private_chat(self):
        def update(kind, code, chat):
            return {"message": {"chat": {"type":kind,"id":chat}, "text":code}}
        payload={"result":[update("private","/start secret",5),update("private","/start other",6),
                           update("group","/start secret",-7)]}
        self.assertEqual(paired_chat(payload,"/start secret"),5)
        self.assertIsNone(paired_chat(payload,"/start wrong"))
        self.assertEqual(paired_chat({"result":[update("private","secret",9)]},"/start secret"),9)
        self.assertEqual(paired_chat({"result":[update("private"," /start   secret ",9)]},"/start secret"),9)
        self.assertIsNone(paired_chat({"result":[update("private","/start",9)]},"/start secret"))
        link = pairing_link({"result":{"username":"pivluma_test_bot"}},"pivluma_example")
        self.assertEqual(link.toString(),"https://t.me/pivluma_test_bot?start=pivluma_example")
        self.assertIsNone(pairing_link({"result":{"username":"other.com/test"}},"pivluma_example"))
        self.assertTrue(result_status(429,{}))
        self.assertEqual(result_status(200,{"ok":True}),"")

    @unittest.skipUnless(sys.platform=="win32","DPAPI is Windows-only")
    def test_windows_encrypted_settings_and_opt_in_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            window=QWidget()
            window.settings=QSettings(str(Path(directory)/"test.ini"), QSettings.Format.IniFormat)
            sender=Telegram(window)
            token="123456:"+("a"*35)
            conf={"token":token,"chat":101,"events":["price"],"enabled":True}
            sender.save(conf)
            self.assertNotIn(token,(Path(directory)/"test.ini").read_text())
            restored=Telegram(window)
            restored.load()
            self.assertEqual(restored.config,conf)
            with patch.object(restored,"request") as request:
                restored.send("daily","Skipped")
                restored.send("price","Alert")
                request.assert_called_once()
                self.assertEqual(request.call_args.args[:3],
                                 (token,"sendMessage",{"chat_id":101,"text":"Pivluma · Alert"}))
            restored.save({})
            self.assertIsNone(window.settings.value(KEY))
