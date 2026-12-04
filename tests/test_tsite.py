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

    def get_rsync_cmd(self, run_config) -> str:
        """
        get the rsync command of a site sync without touching any server
        """
        from mwstools_backend.remote import Remote

        remote = Remote.__new__(Remote)
        remote.log = MagicMock()
        cmds = []

        def run(cmd, run_config=None):
            cmds.append(cmd)
            return MagicMock(returncode=0)

        with (
            patch.object(Remote, "get_file_stats", return_value=None),
            patch.object(
                Remote,
                "prepare_target_directory",
                return_value=MagicMock(returncode=0),
            ),
            patch.object(Remote, "run", side_effect=run),
            patch.object(
                Remote,
                "run_cmds_as_single_cmd",
                return_value=MagicMock(returncode=0),
            ),
        ):
            remote.rsync(
                source_path="source-host:/var/www/mediawiki/sites/wiki.example.com",
                target_path="/var/www/mediawiki/sites/wiki.example.com",
                marker_file=".sync_done",
                message="wiki.example.com",
                run_config=run_config,
            )
        rsync_cmds = [cmd for cmd in cmds if cmd.startswith("rsync ")]
        self.assertEqual(1, len(rsync_cmds))
        return rsync_cmds[0]

    def testSiteSyncExcludesRCS(self):
        """
        the site sync leaves out RCS directories - the version history of
        configuration files is host local and often readable by root only (#20)
        """
        from mwstools_backend.remote import RunConfig

        rsync_cmd = self.get_rsync_cmd(RunConfig(timeout=30, update=True))
        self.assertIn("--exclude=RCS/", rsync_cmd)

    def testSiteSyncDeleteIsOptional(self):
        """
        the site sync never deletes on the target by default -
        a backup must not lose files by a sync (#21)
        """
        from mwstools_backend.remote import RunConfig

        rsync_cmd = self.get_rsync_cmd(RunConfig(timeout=30, update=True))
        self.assertNotIn("--delete", rsync_cmd)
        rsync_cmd = self.get_rsync_cmd(RunConfig(timeout=30, update=True, delete=True))
        self.assertIn(" --delete ", rsync_cmd)
        self.assertIn("--exclude=RCS/", rsync_cmd)

    def testDatabaseOption(self):
        """
        --database names the database to transfer instead of
        the $wgDBname of LocalSettings.php
        """
        task = self.get_task(database_setting="wiki")
        task.args = SimpleNamespace(update=False, database="wiki143")
        wiki = task.get_wiki_sql()
        self.assertEqual("wiki143", wiki.database_setting)
        self.assertEqual("wiki143", wiki.database)
        self.assertEqual(
            "/var/backup/sqlbackup/today/wiki143_full.sql", task.source_backup_path
        )
        self.assertEqual(
            "/var/backup/sqlbackup/today/wiki143_full.sql", task.target_backup_path
        )
        # without the option the setting of LocalSettings.php is kept
        task = self.get_task(database_setting="wiki")
        wiki = task.get_wiki_sql()
        self.assertEqual("wiki", wiki.database_setting)
        self.assertEqual(
            "/var/backup/sqlbackup/today/wiki_full.sql", task.source_backup_path
        )
