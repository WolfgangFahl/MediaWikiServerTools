"""
Created on 2026-12-03

@author: wf
"""

import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from basemkit.basetest import Basetest

from mwstools_backend.sql_backup import SqlBackup
from mwstools_backend.tsite import TransferTask


class TestTsite(Basetest):
    """
    test the transfer task of tsite without touching any server
    """

    def setUp(self, debug=False, profile=True):
        Basetest.setUp(self, debug=debug, profile=profile)

    def get_task(self, database_setting) -> TransferTask:
        """
        get a transfer task with mocked servers and wiki site
        """
        task = TransferTask.__new__(TransferTask)
        task.debug = False
        task.progress = False
        task.timeout = 30
        task.args = SimpleNamespace(update=False)
        task.source = SimpleNamespace(
            hostname="source-host",
            sql_backup_path="/var/backup/sqlbackup",
            mysql_root_script="sudo mysql -u root",
            mysql_dump_script="sudo mysqldump -u root",
            remote=MagicMock(host="source-host"),
        )
        task.target = SimpleNamespace(
            hostname="target-host",
            sql_backup_path="/var/backup/sqlbackup",
            remote=MagicMock(host="target-host"),
        )
        task.wiki_site = MagicMock()
        task.wiki_site.hostname = "wiki.example.com"
        task.wiki_site.localSettings = "/var/www/html/LocalSettings.php"
        task.wiki_site.database_setting = database_setting
        return task

    def testUnknownSourceDatabase(self):
        """
        an unreadable $wgDBname stops the sql backup step
        before any dump is looked up or created (#19)
        """
        task = self.get_task(database_setting=None)
        with (
            patch("mwstools_backend.tsite.Checks.check_age") as check_age,
            patch("mwstools_backend.tsite.SqlBackup") as sql_backup,
        ):
            result = task.check_sql_backup()
        self.assertFalse(result)
        check_age.assert_not_called()
        sql_backup.assert_not_called()

    def testMissingSourceDump(self):
        """
        a missing source dump is created with the arguments
        SqlBackup actually has (#19)
        """
        task = self.get_task(database_setting="examplewiki")
        accepted = set(inspect.signature(SqlBackup.__init__).parameters)
        with (
            patch("mwstools_backend.tsite.Checks.check_age", return_value=None),
            patch("mwstools_backend.tsite.SqlBackup") as sql_backup,
        ):
            result = task.check_sql_backup()
        # the mocked dump is still missing afterwards
        self.assertFalse(result)
        sql_backup.assert_called_once()
        kwargs = sql_backup.call_args.kwargs
        self.assertTrue(set(kwargs) <= accepted, f"{set(kwargs) - accepted}")
        self.assertEqual("/var/backup/sqlbackup", kwargs["backup_dir"])
        sql_backup.return_value.perform_backup.assert_called_once_with(
            database="examplewiki", full=True
        )
