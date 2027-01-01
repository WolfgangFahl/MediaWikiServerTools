"""
Created on 2026-12-04

offline tests for wikisync (#22)

@author: wf
"""

import gzip
import json
import os
import tempfile

from basemkit.basetest import Basetest

from mwstools_backend.wiki_sync import (
    Delta,
    DumpInfo,
    Endpoint,
    Endpoints,
    Executor,
    WikiSync,
    mw_timestamp,
)

RCS = [
    {
        "type": "edit",
        "title": "Main Page",
        "revid": 105,
        "user": "Alice",
        "timestamp": "2026-12-04T05:00:00Z",
    },
    {
        "type": "new",
        "title": "Day/2026-12-04",
        "revid": 103,
        "user": "Bob",
        "timestamp": "2026-12-04T04:00:00Z",
    },
    {
        "type": "edit",
        "title": "Main Page",
        "revid": 101,
        "user": "Alice",
        "timestamp": "2026-12-03T20:00:00Z",
    },
    {
        "type": "log",
        "title": "File:Shot 1.png",
        "revid": 104,
        "user": "Bob",
        "timestamp": "2026-12-04T04:30:00Z",
        "logtype": "upload",
        "logaction": "upload",
        "logparams": {"img_sha1": "abc"},
    },
    {
        "type": "log",
        "title": "Old name",
        "revid": 0,
        "user": "Alice",
        "timestamp": "2026-12-04T03:00:00Z",
        "logtype": "move",
        "logaction": "move",
        "logparams": {"target_ns": 0, "target_title": "New name"},
    },
    {
        "type": "log",
        "title": "Spam",
        "revid": 0,
        "user": "Alice",
        "timestamp": "2026-12-04T03:30:00Z",
        "logtype": "delete",
        "logaction": "delete",
    },
    {
        "type": "log",
        "title": "User:Carol",
        "revid": 0,
        "user": "Carol",
        "timestamp": "2026-12-04T02:00:00Z",
        "logtype": "newusers",
        "logaction": "create",
    },
]

DUMP_XML = """<mediawiki xmlns="http://www.mediawiki.org/xml/export-0.11/" version="0.11">
  <siteinfo><sitename>Test</sitename></siteinfo>
  <page><title>Main Page</title><ns>0</ns><id>1</id>
    <revision><id>101</id><timestamp>2026-12-03T20:00:00Z</timestamp><sha1>aaa</sha1></revision>
  </page>
  <page><title>Day/2026-12-04</title><ns>0</ns><id>2</id>
    <revision><id>103</id><timestamp>2026-12-04T04:00:00Z</timestamp><sha1>bbb</sha1></revision>
  </page>
  <page><title>File:Shot 1.png</title><ns>6</ns><id>3</id>
    <revision><id>104</id><timestamp>2026-12-04T04:30:00Z</timestamp><sha1>ccc</sha1></revision>
  </page>
  <page><title>Main Page</title><ns>0</ns><id>1</id>
    <revision><id>105</id><timestamp>2026-12-04T05:00:00Z</timestamp><sha1>ddd</sha1></revision>
  </page>
</mediawiki>
"""


class RecordingExecutor(Executor):
    """
    records commands instead of running them
    """

    def __init__(self):
        super().__init__(run=False, verbose=False)
        self.cmds = []

    def shell(self, ep, cmd, capture=False, force=False):
        self.cmds.append((ep.name, cmd))
        return super().shell(ep, cmd, capture=capture, force=False)

    def stream_to_file(self, ep, cmd, path):
        self.cmds.append((ep.name, cmd))
        return 0

    def put(self, ep, local_path, remote_path):
        self.cmds.append((ep.name, f"put {local_path} {remote_path}"))
        return 0


class TestWikiSync(Basetest):
    """
    test the delta derivation, commands, dump parsing and state handling
    """

    def setUp(self, debug=False, profile=True):
        Basetest.setUp(self, debug=debug, profile=profile)
        self.tmp = tempfile.mkdtemp()
        self.source = Endpoint(
            name="prod",
            wiki_id="prod",
            host="wikihost.example.com",
            mw_root="/var/www/mediawiki/code",
            site_env="SERVER_NAME",
            site="wiki.example.com",
            use_run_php=False,
            sudo_user="www-data",
            image_dir="/srv/images",
            smw=True,
        )
        self.target = Endpoint(
            name="prod143",
            wiki_id="prod143",
            host="wikihost.example.com",
            mw_root="/var/www/mediawiki/code143",
            site_env="WIKI_SITE",
            site="wiki.example.com",
            use_run_php=True,
            sudo_user="www-data",
            image_dir="/srv/images",
            smw=True,
        )

    def get_sync(self) -> WikiSync:
        sync = WikiSync(self.source, self.target, work_dir=self.tmp, state_dir=self.tmp)
        sync.executor = RecordingExecutor()
        return sync

    def test_delta(self):
        delta = Delta.of_recentchanges(
            "2026-12-03T15:58:45Z", "2026-12-04T06:00:00Z", RCS
        )
        self.assertEqual(
            ["Day/2026-12-04", "File:Shot 1.png", "Main Page"], delta.titles
        )
        self.assertEqual(101, delta.revid_min)
        self.assertEqual(105, delta.revid_max)
        self.assertEqual(4, len(delta.revids))
        self.assertEqual(["File:Shot 1.png"], delta.uploads)
        self.assertEqual(["Old name"], [e.title for e in delta.moves])
        self.assertEqual("New name", delta.moves[0].target_title)
        self.assertEqual(["Spam"], [e.title for e in delta.deletes])
        # user creation is not a reported log event
        self.assertNotIn("newusers", [e.logtype for e in delta.log_events])
        self.assertEqual({"edit": 2, "new": 1, "log": 4}, delta.counts)
        if self.debug:
            print(delta.summary())

    def test_maint_cmd(self):
        legacy = self.source.maint_cmd("dumpBackup", ["--revrange"])
        self.assertEqual(
            "cd /var/www/mediawiki/code && sudo -u www-data env "
            "SERVER_NAME=wiki.example.com php maintenance/dumpBackup.php --revrange",
            legacy,
        )
        modern = self.target.maint_cmd(
            "importDump", ["--no-updates", "/tmp/a b.xml.gz"]
        )
        self.assertEqual(
            "cd /var/www/mediawiki/code143 && sudo -u www-data env "
            "WIKI_SITE=wiki.example.com php maintenance/run.php importDump "
            "--no-updates '/tmp/a b.xml.gz'",
            modern,
        )
        plain = Endpoint(name="standalone", mw_root="/opt/mw")
        self.assertEqual(
            "cd /opt/mw && env php maintenance/run.php initSiteStats --update",
            plain.maint_cmd("initSiteStats", ["--update"]),
        )

    def test_container(self):
        """
        an endpoint in a docker container runs its commands by docker exec
        """
        ep = Endpoint(
            name="canasta",
            host="wikihost",
            container="mywiki-web-1",
            mw_root="/var/www/mediawiki/w",
        )
        cmd = ep.maint_cmd("dumpBackup", ["--quiet"])
        self.assertEqual(
            "docker exec -i mywiki-web-1 bash -c "
            "'cd /var/www/mediawiki/w && env php maintenance/run.php dumpBackup --quiet'",
            cmd,
        )

    def test_dump_range(self):
        """
        the dump uses the revision range without a page list, end exclusive
        """
        sync = self.get_sync()
        delta = Delta.of_recentchanges("a", "b", RCS)
        sync.dump(delta)
        _name, cmd = sync.executor.cmds[0]
        self.assertIn("--revstart=101", cmd)
        self.assertIn("--revend=106", cmd)
        self.assertNotIn("--pagelist", cmd)
        self.assertNotIn("--current", cmd)

    def test_import_and_log(self):
        sync = self.get_sync()
        delta = Delta.of_recentchanges("a", "b", RCS)
        sync.apply_moves(delta)
        sync.import_dump(updates=False)
        sync.apply_deletes(delta)
        cmds = [cmd for _name, cmd in sync.executor.cmds]
        joined = "\n".join(cmds)
        self.assertIn("moveBatch", joined)
        self.assertIn("deleteBatch", joined)
        self.assertLess(joined.index("moveBatch"), joined.index("importDump"))
        self.assertLess(joined.index("importDump"), joined.index("deleteBatch"))
        self.assertIn("importDump --no-updates", joined)
        self.assertIn("initSiteStats --update", joined)
        self.assertIn("rebuildrecentchanges", joined)
        # dry run: the commands are not executed
        self.assertFalse(sync.executor.run)

    def test_dump_info(self):
        path = os.path.join(self.tmp, "dump.xml.gz")
        with gzip.open(path, "wt", encoding="utf-8") as f:
            f.write(DUMP_XML)
        info = DumpInfo.of_file(path)
        self.assertEqual(3, len(info.pages))
        self.assertEqual(4, info.revision_count)
        # the page listed twice keeps both revisions
        self.assertEqual("ddd", info.latest("Main Page").sha1)
        self.assertEqual(6, info.pages["File:Shot 1.png"][0])
        self.assertEqual("20261204050000", mw_timestamp(info.timestamps[-1]))

    def test_refresh(self):
        path = os.path.join(self.tmp, "dump.xml.gz")
        with gzip.open(path, "wt", encoding="utf-8") as f:
            f.write(DUMP_XML)
        sync = self.get_sync()
        sync.refresh(DumpInfo.of_file(path))
        _name, cmd = sync.executor.cmds[0]
        self.assertIn("SemanticMediaWiki/maintenance/rebuildData.php --page", cmd)
        self.assertIn("'Day/2026-12-04|File:Shot 1.png|Main Page'", cmd)

    def test_state_fallback(self):
        sync = self.get_sync()
        self.assertEqual({}, sync.load_state())
        legacy = os.path.join(self.tmp, "prod143.json")
        with open(legacy, "w") as f:
            json.dump({"last_sync": "2026-08-12T00:00:00Z"}, f)
        self.assertEqual("2026-08-12T00:00:00Z", sync.load_state()["last_sync"])
        pair = os.path.join(self.tmp, "prod-prod143.json")
        with open(pair, "w") as f:
            json.dump({"last_sync": "2026-12-04T00:00:00Z"}, f)
        self.assertEqual("2026-12-04T00:00:00Z", sync.load_state()["last_sync"])

    def test_example_endpoints(self):
        here = os.path.dirname(__file__)
        path = os.path.join(here, "..", "examples", "endpoints.yaml")
        endpoints = Endpoints.of_yaml(path)
        prod = endpoints.get("prod")
        self.assertFalse(prod.use_run_php)
        self.assertEqual("SERVER_NAME", prod.site_env)
        self.assertTrue(endpoints.get("prod143").use_run_php)
        with self.assertRaises(KeyError):
            endpoints.get("unknown")

    def test_images_shared(self):
        """
        shared mode copies from the hashed path and registers with importImages
        """
        sync = self.get_sync()
        sync.fetch_imageinfo = lambda titles: [
            {
                "title": "File:Shot 1.png",
                "url": "https://wiki.example.com/images/site/a/ab/Shot_1.png",
                "user": "Bob",
                "timestamp": "2026-12-04T04:30:00Z",
                "comment": "upload",
            }
        ]
        delta = Delta.of_recentchanges("a", "b", RCS)
        sync.images(delta, "shared")
        prep = sync.executor.cmds[0][1]
        imp = sync.executor.cmds[1][1]
        self.assertIn("cp -p /srv/images/a/ab/Shot_1.png", prep)
        self.assertIn("/Shot 1.png'", prep)
        self.assertIn(
            "importImages --skip-dupes --user=Bob --timestamp=20261204043000", imp
        )
