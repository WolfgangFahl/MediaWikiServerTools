"""
Created on 2026-12-04

wikisync - standing delta sync between two MediaWiki instances (#22)

Ported from update-auf-1.43/scripts/sync_wiki and made generic:
source and target are endpoints described in a local YAML file.

Method:
  1. window: state file (last sync) or --since -> --until (default: now)
  2. recentchanges (edit|new|log) on the source for the window
  3. rev_id range [min, max] of the window, page list, uploads, log events
  4. dumpBackup.php --revrange --revstart=min --revend=max+1 on the source
     (no --pagelist: with a page list dumpBackup ignores the revision range)
  5. moves (--apply-log) before, importDump on the target, deletes (--apply-log) after
  6. initSiteStats --update, rebuildrecentchanges, optional --refresh
  7. images: wikipush, scp or shared (importImages --skip-dupes)
  8. verify: the latest revision of every page in the dump is the latest on the target

Dry-run by default: --run executes.

@author: wf
"""

import gzip
import json
import os
import shlex
import socket
import subprocess
import sys
import xml.etree.ElementTree as ET
from argparse import ArgumentParser, Namespace, RawDescriptionHelpFormatter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote

import yaml

STATE_DIR = os.path.expanduser("~/.sync_wiki")
DEFAULT_ENDPOINTS = os.path.join(STATE_DIR, "endpoints.yaml")
FILE_NS = 6
LOG_REPORT_TYPES = ("delete", "move", "upload", "import", "merge", "protect")


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mw_timestamp(iso: str) -> str:
    """
    convert an ISO 8601 timestamp 2026-12-04T05:37:34Z to the
    MediaWiki database form 20261204053734
    """
    return "".join(c for c in iso if c.isdigit())[:14]


@dataclass
class Endpoint:
    """
    a MediaWiki instance as seen from the sync controller
    """

    name: str
    # wikiId of ~/.mediawiki-japi for API access and wikipush
    wiki_id: Optional[str] = None
    # ssh host; localhost or this machine runs commands directly
    host: str = "localhost"
    mw_root: str = "/var/www/mediawiki/code"
    # how the farm selects the site on the command line: WIKI_SITE, SERVER_NAME or None
    site_env: Optional[str] = None
    site: Optional[str] = None
    # 1.40+: maintenance/run.php <Script>; older: maintenance/<Script>.php
    use_run_php: bool = True
    sudo_user: Optional[str] = None
    image_dir: Optional[str] = None
    smw: bool = False
    tmp_dir: str = "/tmp"
    # docker container that holds the MediaWiki tree e.g. of a Canasta wiki;
    # maintenance commands then run by docker exec on the host
    container: Optional[str] = None

    @classmethod
    def of_dict(cls, name: str, d: dict) -> "Endpoint":
        return cls(name=name, **d)

    @property
    def is_local(self) -> bool:
        local_names = {"localhost", socket.gethostname(), socket.getfqdn()}
        return self.host in local_names

    def php_prefix(self) -> str:
        """
        the cd, sudo and environment part of a maintenance command
        """
        parts = [f"cd {shlex.quote(self.mw_root)} &&"]
        if self.sudo_user:
            parts.append(f"sudo -u {shlex.quote(self.sudo_user)}")
        parts.append("env")
        if self.site_env and self.site:
            parts.append(f"{self.site_env}={shlex.quote(self.site)}")
        parts.append("php")
        return " ".join(parts)

    def wrap(self, cmd: str) -> str:
        """
        the command as run on the host: inside the container if there is one
        """
        if self.container:
            cmd = f"docker exec -i {shlex.quote(self.container)} bash -c {shlex.quote(cmd)}"
        return cmd

    def maint_cmd(self, script: str, args: List[str] = None) -> str:
        """
        the shell command to run a core maintenance script

        Args:
            script: script name without .php e.g. importDump
            args: arguments, quoted here
        """
        args = args or []
        if self.use_run_php:
            script_part = f"maintenance/run.php {script}"
        else:
            script_part = f"maintenance/{script}.php"
        quoted = " ".join(shlex.quote(a) for a in args)
        cmd = f"{self.php_prefix()} {script_part} {quoted}".rstrip()
        return self.wrap(cmd)

    def script_cmd(self, path: str, args: List[str] = None) -> str:
        """
        the shell command to run a maintenance script by path, e.g. of an extension
        """
        args = args or []
        quoted = " ".join(shlex.quote(a) for a in args)
        return self.wrap(f"{self.php_prefix()} {shlex.quote(path)} {quoted}".rstrip())


@dataclass
class Endpoints:
    """
    the endpoints of the local configuration file
    """

    endpoints: Dict[str, Endpoint] = field(default_factory=dict)

    @classmethod
    def of_yaml(cls, path: str) -> "Endpoints":
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        endpoints = {
            name: Endpoint.of_dict(name, d)
            for name, d in (data.get("endpoints") or {}).items()
        }
        return cls(endpoints=endpoints)

    def get(self, name: str) -> Endpoint:
        if name not in self.endpoints:
            known = ", ".join(sorted(self.endpoints))
            raise KeyError(f"unknown endpoint {name} - known: {known}")
        return self.endpoints[name]


@dataclass
class LogEvent:
    logtype: str
    logaction: str
    title: str
    timestamp: str
    params: dict = field(default_factory=dict)

    @property
    def target_title(self) -> Optional[str]:
        return self.params.get("target_title")


@dataclass
class Delta:
    """
    the changes of the source in a window
    """

    since: str
    until: str
    titles: List[str] = field(default_factory=list)
    revids: List[int] = field(default_factory=list)
    counts: Dict[str, int] = field(default_factory=dict)
    users: Dict[str, int] = field(default_factory=dict)
    uploads: List[str] = field(default_factory=list)
    log_events: List[LogEvent] = field(default_factory=list)

    @property
    def revid_min(self) -> int:
        return min(self.revids) if self.revids else 0

    @property
    def revid_max(self) -> int:
        return max(self.revids) if self.revids else 0

    @property
    def moves(self) -> List[LogEvent]:
        return [e for e in self.log_events if e.logtype == "move"]

    @property
    def deletes(self) -> List[LogEvent]:
        return [
            e
            for e in self.log_events
            if e.logtype == "delete" and e.logaction == "delete"
        ]

    @classmethod
    def of_recentchanges(cls, since: str, until: str, rcs: List[dict]) -> "Delta":
        """
        derive the delta from recentchanges entries

        Args:
            since: window start
            until: window end
            rcs: recentchanges entries with rcprop title|ids|timestamp|user|loginfo
        """
        delta = cls(since=since, until=until)
        titles = set()
        uploads = set()
        for rc in rcs:
            rctype = rc.get("type")
            delta.counts[rctype] = delta.counts.get(rctype, 0) + 1
            user = rc.get("user")
            if user:
                delta.users[user] = delta.users.get(user, 0) + 1
            revid = int(rc.get("revid") or 0)
            title = rc.get("title")
            if rctype in ("edit", "new"):
                titles.add(title)
                if revid:
                    delta.revids.append(revid)
            elif rctype == "log":
                logtype = rc.get("logtype")
                if logtype == "upload":
                    uploads.add(title)
                    # an upload creates or edits the file description page
                    if revid:
                        titles.add(title)
                        delta.revids.append(revid)
                if logtype in LOG_REPORT_TYPES:
                    delta.log_events.append(
                        LogEvent(
                            logtype=logtype,
                            logaction=rc.get("logaction"),
                            title=title,
                            timestamp=rc.get("timestamp"),
                            params=dict(rc.get("logparams") or {}),
                        )
                    )
        delta.titles = sorted(titles)
        delta.uploads = sorted(uploads)
        delta.log_events.sort(key=lambda e: e.timestamp)
        return delta

    def summary(self) -> str:
        counts = ", ".join(f"{k} {v}" for k, v in sorted(self.counts.items()))
        users = ", ".join(f"{k} {v}" for k, v in sorted(self.users.items()))
        lines = [
            f"window    : {self.since} -> {self.until}",
            f"entries   : {counts or 'none'}",
            f"users     : {users or 'none'}",
            f"pages     : {len(self.titles)}",
            f"revisions : {len(self.revids)}  rev_id {self.revid_min} - {self.revid_max}",
            f"uploads   : {len(self.uploads)}",
        ]
        for e in self.log_events:
            if e.logtype != "upload":
                target = f" -> {e.target_title}" if e.target_title else ""
                lines.append(
                    f"log       : {e.timestamp} {e.logtype}/{e.logaction} {e.title}{target}"
                )
        return "\n".join(lines)


@dataclass
class DumpRevision:
    timestamp: str
    sha1: Optional[str]


@dataclass
class DumpInfo:
    """
    what an XML dump contains: pages with namespace and their revisions
    """

    pages: Dict[str, Tuple[int, List[DumpRevision]]] = field(default_factory=dict)

    @property
    def revision_count(self) -> int:
        return sum(len(revs) for _ns, revs in self.pages.values())

    @property
    def timestamps(self) -> List[str]:
        return sorted(r.timestamp for _ns, revs in self.pages.values() for r in revs)

    def latest(self, title: str) -> DumpRevision:
        _ns, revs = self.pages[title]
        return max(revs, key=lambda r: r.timestamp)

    @classmethod
    def of_file(cls, path: str) -> "DumpInfo":
        opener = gzip.open if path.endswith(".gz") else open
        info = cls()
        title = None
        ns = 0
        revs: List[DumpRevision] = []
        with opener(path, "rb") as fh:
            for _event, elem in ET.iterparse(fh, events=("end",)):
                tag = elem.tag.rsplit("}", 1)[-1]
                if tag == "title":
                    title = elem.text
                elif tag == "ns" and title is not None:
                    ns = int(elem.text or 0)
                elif tag == "revision":
                    ts = sha1 = None
                    for child in elem:
                        ctag = child.tag.rsplit("}", 1)[-1]
                        if ctag == "timestamp":
                            ts = child.text
                        elif ctag == "sha1":
                            sha1 = child.text
                    revs.append(DumpRevision(timestamp=ts, sha1=sha1))
                    elem.clear()
                elif tag == "page":
                    # a revision range dump may list a page more than once
                    info.pages.setdefault(title, (ns, []))[1].extend(revs)
                    title, ns, revs = None, 0, []
                    elem.clear()
        return info


class Executor:
    """
    runs shell commands on an endpoint's host, honoring the dry-run gate
    """

    def __init__(self, run: bool = False, verbose: bool = True):
        self.run = run
        self.verbose = verbose

    def argv(self, host: str, cmd: str, local: bool) -> List[str]:
        if local:
            return ["bash", "-c", cmd]
        return ["ssh", "-o", "BatchMode=yes", host, cmd]

    def shell(
        self,
        ep: Endpoint,
        cmd: str,
        capture: bool = False,
        force: bool = False,
    ) -> subprocess.CompletedProcess:
        """
        run cmd on the endpoint's host

        Args:
            force: run even in dry-run mode (only for read-only commands)
        """
        argv = self.argv(ep.host, cmd, ep.is_local)
        if self.verbose:
            print(f"[RUN] {ep.name}: {cmd}")
        if not (self.run or force):
            print("  [DRY-RUN] skipped")
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.run(
            argv,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
        )

    def stream_to_file(self, ep: Endpoint, cmd: str, path: str) -> int:
        """
        run cmd on the endpoint's host and write its stdout gzipped to path
        """
        print(f"[RUN] {ep.name}: {cmd} | gzip > {path}")
        if not self.run:
            print("  [DRY-RUN] skipped")
            return 0
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        argv = self.argv(ep.host, cmd, ep.is_local)
        with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=sys.stderr) as proc:
            with gzip.open(path, "wb") as fh:
                while chunk := proc.stdout.read(65536):
                    fh.write(chunk)
            proc.wait()
            return proc.returncode

    def put(self, ep: Endpoint, local_path: str, remote_path: str) -> int:
        """
        copy a local file to the endpoint's host
        """
        if ep.is_local:
            argv = ["cp", local_path, remote_path]
        else:
            argv = ["scp", "-q", local_path, f"{ep.host}:{remote_path}"]
        print(f"[COPY] {' '.join(argv)}")
        if not self.run:
            print("  [DRY-RUN] skipped")
            return 0
        return subprocess.run(argv).returncode


class WikiSync:
    """
    delta sync from a source endpoint to a target endpoint
    """

    def __init__(
        self,
        source: Endpoint,
        target: Endpoint,
        run: bool = False,
        work_dir: str = None,
        state_dir: str = STATE_DIR,
    ):
        self.source = source
        self.target = target
        self.executor = Executor(run=run)
        self.run = run
        self.state_dir = state_dir
        self.work_dir = work_dir or os.path.join(state_dir, "work")
        self.pair = f"{source.name}-{target.name}"
        self.dump_file = os.path.join(self.work_dir, f"delta_{self.pair}.xml.gz")
        self._site = None

    # state
    def state_path(self, name: str = None) -> str:
        return os.path.join(self.state_dir, f"{name or self.pair}.json")

    def load_state(self) -> dict:
        """
        the state of this pair, falling back to the old per-target state file
        """
        for path in (self.state_path(), self.state_path(self.target.name)):
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
        return {}

    def save_state(self, state: dict) -> None:
        if not self.run:
            print(f"[STATE] [DRY-RUN] would save {state}")
            return
        os.makedirs(self.state_dir, exist_ok=True)
        state["saved"] = utcnow_iso()
        with open(self.state_path(), "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        print(f"[STATE] {self.state_path()}: {state}")

    # source API
    @property
    def site(self):
        if self._site is None:
            from wikibot3rd.wikiclient import WikiClient

            client = WikiClient.of_wiki_id(self.source.wiki_id)
            if client.needs_login:
                client.login()
            self._site = client.get_site()
        return self._site

    def api_list(self, list_name: str, **params) -> List[dict]:
        """
        all entries of an API query list, following continuation
        """
        items = []
        cont = {}
        while True:
            data = self.site.api("query", list=list_name, **params, **cont)
            items.extend(data.get("query", {}).get(list_name, []))
            if "continue" not in data:
                break
            cont = dict(data["continue"])
        return items

    def fetch_delta(self, since: str, until: str) -> Delta:
        rcs = self.api_list(
            "recentchanges",
            rcstart=until,
            rcend=since,
            rcdir="older",
            rclimit="500",
            rctype="edit|new|log",
            rcprop="title|ids|timestamp|user|loginfo",
        )
        return Delta.of_recentchanges(since, until, rcs)

    def fetch_imageinfo(self, titles: List[str]) -> List[dict]:
        infos = []
        for i in range(0, len(titles), 50):
            data = self.site.api(
                "query",
                prop="imageinfo",
                titles="|".join(titles[i : i + 50]),
                iiprop="url|user|timestamp|comment",
            )
            for page in data.get("query", {}).get("pages", {}).values():
                for ii in page.get("imageinfo", []):
                    infos.append({"title": page["title"], **ii})
        return infos

    # steps
    def dump(self, delta: Delta) -> int:
        if not delta.revids:
            print("[DUMP] no revisions in the window")
            return 0
        cmd = self.source.maint_cmd(
            "dumpBackup",
            [
                "--revrange",
                f"--revstart={delta.revid_min}",
                # --revend is exclusive
                f"--revend={delta.revid_max + 1}",
                "--quiet",
            ],
        )
        return self.executor.stream_to_file(self.source, cmd, self.dump_file)

    def check(self) -> Optional[DumpInfo]:
        if not os.path.isfile(self.dump_file):
            print(f"[CHECK] no dump file {self.dump_file}")
            return None
        info = DumpInfo.of_file(self.dump_file)
        ts = info.timestamps
        print(
            f"[CHECK] {self.dump_file}: {len(info.pages)} pages, "
            f"{info.revision_count} revisions, "
            f"{ts[0] if ts else '-'} - {ts[-1] if ts else '-'}"
        )
        return info

    def apply_moves(self, delta: Delta) -> int:
        moves = [e for e in delta.moves if e.target_title]
        if not moves:
            return 0
        lines = "\n".join(f"{e.title}|{e.target_title}" for e in moves)
        listfile = f"{self.target.tmp_dir}/wikisync_{self.pair}_moves.txt"
        write = f"printf %s {shlex.quote(lines + chr(10))} > {listfile}"
        rc = self.executor.shell(self.target, write).returncode
        if rc == 0:
            cmd = self.target.maint_cmd(
                "moveBatch", ["--noredirects", "-r", "wikisync", listfile]
            )
            rc = self.executor.shell(self.target, cmd).returncode
        return rc

    def apply_deletes(self, delta: Delta) -> int:
        if not delta.deletes:
            return 0
        lines = "\n".join(e.title for e in delta.deletes)
        listfile = f"{self.target.tmp_dir}/wikisync_{self.pair}_deletes.txt"
        write = f"printf %s {shlex.quote(lines + chr(10))} > {listfile}"
        rc = self.executor.shell(self.target, write).returncode
        if rc == 0:
            cmd = self.target.maint_cmd("deleteBatch", ["-r", "wikisync", listfile])
            rc = self.executor.shell(self.target, cmd).returncode
        return rc

    def import_dump(self, updates: bool = False) -> int:
        remote_dump = f"{self.target.tmp_dir}/{os.path.basename(self.dump_file)}"
        rc = self.executor.put(self.target, self.dump_file, remote_dump)
        if rc != 0:
            return rc
        args = [] if updates else ["--no-updates"]
        cmd = self.target.maint_cmd("importDump", args + [remote_dump])
        rc = self.executor.shell(self.target, cmd).returncode
        if rc != 0:
            return rc
        for script, args in (
            ("initSiteStats", ["--update"]),
            ("rebuildrecentchanges", []),
        ):
            rc = self.executor.shell(
                self.target, self.target.maint_cmd(script, args)
            ).returncode
            if rc != 0:
                return rc
        return 0

    def refresh(self, info: DumpInfo) -> int:
        """
        update SMW data of the imported pages
        """
        if not self.target.smw or not info or not info.pages:
            return 0
        rc = 0
        titles = sorted(info.pages)
        for i in range(0, len(titles), 50):
            cmd = self.target.script_cmd(
                "extensions/SemanticMediaWiki/maintenance/rebuildData.php",
                ["--page", "|".join(titles[i : i + 50])],
            )
            rc = max(rc, self.executor.shell(self.target, cmd).returncode)
        return rc

    def images(self, delta: Delta, mode: str) -> int:
        if not delta.uploads:
            print("[IMAGES] no uploads in the window")
            return 0
        if mode == "wikipush":
            argv = [
                "wikipush",
                "-s",
                self.source.wiki_id,
                "-t",
                self.target.wiki_id,
                "-f",
                "-i",
                "--withImages",
                "-p",
                *delta.uploads,
            ]
            print(f"[RUN] {' '.join(shlex.quote(a) for a in argv)}")
            if not self.run:
                print("  [DRY-RUN] skipped")
                return 0
            return subprocess.run(argv).returncode
        rc = 0
        for ii in self.fetch_imageinfo(delta.uploads):
            # hashed upload layout: the last three segments x/xy/Name are the
            # path below the upload directory, whatever the upload URL path is
            rel = unquote("/".join(ii["url"].split("/")[-3:]))
            name = ii["title"].split(":", 1)[-1]
            if mode == "scp":
                src = f"{self.source.host}:{self.source.image_dir}/{rel}"
                dst = f"{self.target.host}:{self.target.image_dir}/{rel}"
                argv = ["scp", "-3", "-p", src, dst]
                print(f"[COPY] {' '.join(argv)}")
                if self.run:
                    rc = max(rc, subprocess.run(argv).returncode)
                else:
                    print("  [DRY-RUN] skipped")
            elif mode == "shared":
                tmp = f"{self.target.tmp_dir}/wikisync_img_{ii['timestamp']}"
                tmp = tmp.replace(":", "")
                src = f"{self.target.image_dir}/{rel}"
                prep = (
                    f"mkdir -p {shlex.quote(tmp)} && chmod 755 {shlex.quote(tmp)} && "
                    f"cp -p {shlex.quote(src)} {shlex.quote(tmp + '/' + name)}"
                )
                rc = max(rc, self.executor.shell(self.target, prep).returncode)
                cmd = self.target.maint_cmd(
                    "importImages",
                    [
                        "--skip-dupes",
                        f"--user={ii.get('user', 'Maintenance script')}",
                        f"--timestamp={mw_timestamp(ii['timestamp'])}",
                        f"--summary={ii.get('comment', '')}",
                        tmp,
                    ],
                )
                rc = max(rc, self.executor.shell(self.target, cmd).returncode)
            else:
                raise ValueError(f"unknown image mode {mode}")
        return rc

    def target_latest(self, info: DumpInfo) -> Dict[str, Tuple[str, str]]:
        """
        query latest revision timestamp and sha1 on the target for the dump's pages
        """
        conds = []
        for title, (ns, _revs) in info.pages.items():
            name = title.split(":", 1)[1] if ns != 0 else title
            name = name.replace(" ", "_").replace("'", "''").replace("\\", "\\\\")
            conds.append(f"(page_namespace={ns} AND page_title='{name}')")
        result = {}
        for i in range(0, len(conds), 100):
            query = (
                "SELECT page_namespace AS ns, page_title AS t, rev_timestamp AS ts, "
                "rev_sha1 AS sha1 FROM page JOIN revision ON page_latest=rev_id WHERE "
                + " OR ".join(conds[i : i + 100])
            )
            cmd = self.target.maint_cmd("sql", ["--json", "--query", query])
            proc = self.executor.shell(self.target, cmd, capture=True, force=True)
            if proc.returncode != 0:
                raise RuntimeError(f"sql failed: {proc.stderr}")
            for row in json.loads(proc.stdout or "[]"):
                result[(int(row["ns"]), row["t"])] = (row["ts"], row["sha1"])
        return result

    def verify(self, info: DumpInfo) -> int:
        """
        every page of the dump must have the dump's latest revision as latest on the target
        """
        if not info or not info.pages:
            print("[VERIFY] nothing to verify")
            return 0
        if not self.run:
            print("[VERIFY] [DRY-RUN] skipped")
            return 0
        latest = self.target_latest(info)
        failures = 0
        for title, (ns, _revs) in sorted(info.pages.items()):
            name = title.split(":", 1)[1] if ns != 0 else title
            key = (ns, name.replace(" ", "_"))
            want = info.latest(title)
            got = latest.get(key)
            # dump sha1 is base36 like rev_sha1; the target may carry a newer
            # revision with the same content e.g. the null revision of an image upload
            ok = (
                got is not None
                and got[0] >= mw_timestamp(want.timestamp)
                and (want.sha1 is None or got[1] == want.sha1)
            )
            if not ok:
                failures += 1
                print(f"[VERIFY] ❌ {title}: dump {want.timestamp} target {got}")
            elif got[0] != mw_timestamp(want.timestamp):
                print(f"[VERIFY] ✅ {title}: same content, newer revision {got[0]}")
        print(
            f"[VERIFY] {len(info.pages) - failures}/{len(info.pages)} pages carry the "
            f"dump's latest revision"
        )
        return 1 if failures else 0


def get_parser() -> ArgumentParser:
    parser = ArgumentParser(
        description="wikisync: delta sync between two MediaWiki endpoints (#22)",
        formatter_class=RawDescriptionHelpFormatter,
        epilog="""
Endpoints are configured in ~/.sync_wiki/endpoints.yaml, see examples/endpoints.yaml.
All steps are DRY-RUN unless --run is given.

  wikisync -s media -t media143 --since 2026-12-03T15:58:45Z --delta
  wikisync -s media -t media143 --all --images shared --refresh --run
""",
    )
    parser.add_argument("-s", "--source", required=True, help="source endpoint")
    parser.add_argument("-t", "--target", required=True, help="target endpoint")
    parser.add_argument("--endpoints", default=DEFAULT_ENDPOINTS, help="endpoints yaml")
    parser.add_argument("--since", help="window start (default: state file)")
    parser.add_argument("--until", help="window end (default: now)")
    parser.add_argument("--delta", action="store_true", help="show the delta only")
    parser.add_argument("--dump", action="store_true", help="dump the delta")
    parser.add_argument("--check", action="store_true", help="inspect the dump file")
    parser.add_argument("--import", dest="do_import", action="store_true")
    parser.add_argument(
        "--images", choices=["wikipush", "scp", "shared"], help="sync uploads"
    )
    parser.add_argument(
        "--apply-log", action="store_true", help="apply moves and deletes"
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="import with link updates and refresh SMW data of the imported pages",
    )
    parser.add_argument("--verify", action="store_true")
    parser.add_argument(
        "--all", action="store_true", help="dump, import, verify (plus --images)"
    )
    parser.add_argument("--run", action="store_true", help="execute (default dry-run)")
    parser.add_argument("--work-dir", help="local directory for the dump")
    return parser


def main(argv=None) -> int:
    args: Namespace = get_parser().parse_args(argv)
    endpoints = Endpoints.of_yaml(args.endpoints)
    sync = WikiSync(
        endpoints.get(args.source),
        endpoints.get(args.target),
        run=args.run,
        work_dir=args.work_dir,
    )
    if args.all:
        args.dump = args.do_import = args.verify = True
    state = sync.load_state()
    since = args.since or state.get("last_sync")
    needs_window = args.delta or args.dump or args.images or args.apply_log
    if needs_window and not since:
        print("[ERROR] no state for this pair and no --since given", file=sys.stderr)
        return 1
    until = args.until
    if not until and args.do_import and not args.dump:
        # an import without a dump commits the window of the earlier dump
        until = state.get("pending_end")
    until = until or utcnow_iso()
    print("=" * 60)
    print(f"wikisync {sync.pair}  ({'EXECUTING' if args.run else 'DRY-RUN'})")
    print("=" * 60)
    rc = 0
    delta = None
    if needs_window:
        delta = sync.fetch_delta(since, until)
        print(delta.summary())
    if args.dump:
        rc = sync.dump(delta)
        if rc == 0:
            sync.save_state({**state, "pending_end": until})
    info = None
    if rc == 0 and (args.check or args.do_import or args.verify or args.refresh):
        info = sync.check() if (args.run or args.check) else None
    if rc == 0 and args.apply_log and delta:
        rc = sync.apply_moves(delta)
    if rc == 0 and args.do_import:
        rc = sync.import_dump(updates=args.refresh)
        if rc == 0:
            # the import commits the window, whatever the later steps report
            end = until if args.dump else state.get("pending_end", until)
            sync.save_state({"last_sync": end})
    if rc == 0 and args.apply_log and delta:
        rc = sync.apply_deletes(delta)
    if rc == 0 and args.refresh:
        rc = sync.refresh(info)
    if rc == 0 and args.images and delta:
        rc = sync.images(delta, args.images)
    if rc == 0 and args.verify:
        rc = sync.verify(info)
    print("[OK] wikisync done" if rc == 0 else f"[FAILED] exit code {rc}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
