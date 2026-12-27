# ruff: noqa: E402
import asyncio
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diff import compare, difference
from documents import parse, resolve, snapshot
from dws import DWS, Error, decode
from watches import Watches


class NativeJsonml(unittest.TestCase):
    def test_fragment_without_envelope(self):
        fragment = '["fragment",{},["h2",{"uuid":"heading"},"Title"]]'
        self.assertEqual(decode(fragment)["jsonml"][2][1]["uuid"], "heading")
        for invalid in ("[]", '["other",{}]'):
            with self.assertRaises(Error):
                decode(invalid)
        with self.assertRaises(Error):
            decode(fragment, failed=True)


NODE = "A" * 32
URL = "https://sf-alidocs.dingtalk.com/i/nodes/" + NODE
P = "corp:user"


class Fake:
    body = "private-value"
    user = P
    failure = None
    reads = 0
    fallback = False
    link = None

    async def identity(self):
        return self.user

    async def call(self, op, p, **opts):
        assert p == self.user
        if op == "info":
            return dict(title="Doc", extension="adoc", linkSourceInfo=self.link)
        if op == "versions":
            return dict(versions=[{"version": 0}, {"version": 2}])
        assert op == "read"
        self.reads += 1
        await asyncio.sleep(0.005)
        if self.failure:
            raise self.failure
        v = opts.get("version")
        return dict(
            markdown=self.body if v is None else str(v),
            historyVersion=2 if self.fallback else v,
        )


class Contracts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.cli = Fake()
        self.store = Watches(self.cli, self.home)
        self.addCleanup(self.store.db.close)
        self.ref = (await self.store.open(P, URL))["documentRef"]

    def test_url(self):
        self.assertEqual(
            parse(URL + "?ignore=1#here"), ("sf-alidocs.dingtalk.com", NODE)
        )
        for bad in [
            "http://alidocs.dingtalk.com",
            "https://x@alidocs.dingtalk.com",
            "https://alidocs.dingtalk.com:443",
            "https://alidocs.dingtalk.com.evil",
            "https://alidocs.dingtalk.com/..",
        ]:
            with self.assertRaises(Error):
                parse(bad + "/i/nodes/" + NODE)

    async def test_shortcut_cycle(self):
        self.cli.link = {"nodeId": NODE}
        with self.assertRaisesRegex(Error, "循环"):
            await resolve(self.cli, P, URL)

    async def test_identity_shared_node_and_persistence(self):
        await self.store.refresh(P, self.ref, interval=60)
        alias = (await self.store.open(P, NODE))["documentRef"]
        await self.store.refresh(P, alias, interval=120)
        self.assertEqual(len(self.store.listing(P)["watches"]), 1)
        self.assertEqual(self.store.listing("other:user")["watches"], [])
        with self.assertRaises(Error):
            self.store.lookup("other:user", self.ref)
        other = Watches(self.cli, self.home)
        self.addCleanup(other.db.close)
        self.assertEqual((await other.open(P, URL))["previewInstanceId"], self.ref)
        self.assertFalse(other.listing(P)["watches"][0]["unread"])
        self.assertNotIn(b"private-value", (self.home / "state.sqlite3").read_bytes())
        self.cli.body = "new"
        self.assertFalse((await other.refresh(P, self.ref))["exact"])

    async def test_seen_race(self):
        s = self.store
        base = await s.refresh(P, self.ref, interval=60, mode="memory")
        self.cli.body = "A"
        a = await s.refresh(P, self.ref)
        self.assertEqual(a["changes"][0]["after"], "A")
        self.cli.body = "B"
        b = await s.refresh(P, self.ref)
        for _ in range(2):
            self.assertTrue(s.mark(P, self.ref, a["observedId"])["unread"])
        with self.assertRaises(Error):
            await s.refresh(P, self.ref, baseline=base["baselineId"])
        self.assertFalse(s.mark(P, self.ref, b["observedId"])["unread"])
        s.unwatch(P, self.ref, True)
        self.assertFalse(s.memory)
        self.assertFalse(s.listing(P)["watches"])

    async def test_lease_and_cancel(self):
        s = self.store
        await s.refresh(P, self.ref, interval=60)
        other = Watches(self.cli, self.home)
        self.addCleanup(other.db.close)
        task = asyncio.create_task(s.refresh(P, self.ref))
        await asyncio.sleep(0)
        with self.assertRaisesRegex(Error, "正在检查"):
            await other.refresh(P, self.ref)
        other.unwatch(P, self.ref, True)
        with self.assertRaises(Error):
            await task
        self.assertFalse(s.listing(P)["watches"])

    async def test_coalesce(self):
        await asyncio.gather(*(self.store.full(P, NODE) for _ in range(5)))
        self.assertEqual(self.cli.reads, 1)

    async def test_poll_and_manual_share_observation(self):
        s = self.store
        with patch("watches.time.time", return_value=1000):
            await s.refresh(P, self.ref, interval=60, mode="memory")
        self.cli.body = "changed"
        polled, manual = await asyncio.gather(
            s.refresh(P, self.ref, due=True), s.refresh(P, self.ref)
        )
        self.assertEqual(self.cli.reads, 2)
        self.assertEqual(polled["observedId"], manual["observedId"])
        self.assertTrue(manual["exact"])

    async def test_resume_scheduler(self):
        with patch("watches.time.time", return_value=1000):
            await self.store.refresh(P, self.ref, interval=60)
        other = Watches(self.cli, self.home)
        self.addCleanup(other.db.close)
        self.cli.body = "after restart"
        task = asyncio.create_task(other.poll())
        try:
            async with asyncio.timeout(2):
                while not other.listing(P)["watches"][0]["unread"]:
                    await asyncio.sleep(0.01)
            self.assertEqual(self.cli.reads, 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_auth_and_missing_echo(self):
        from unittest.mock import AsyncMock

        cli = DWS()
        cli.bound = P
        cli.call = AsyncMock(return_value={"corpId": "corp", "userId": "other"})
        with self.assertRaises(Error):
            await cli.identity()
        cli.call = AsyncMock(
            return_value={"corpId": "corp", "userId": "user", "loggedIn": False}
        )
        with self.assertRaises(Error):
            await cli.identity()
        cli.call = AsyncMock(return_value={"markdown": "secret"})
        with self.assertRaises(Error):
            await snapshot(cli, P, NODE, 0)
        for flags in ({"hasMore": True}, {"truncated": True}, {"nextCursor": "next"}):
            cli.call = AsyncMock(return_value={"markdown": "secret", **flags})
            with self.assertRaises(Error):
                await snapshot(cli, P, NODE)

    async def test_switch_during_read(self):
        s = self.store
        await s.refresh(P, self.ref, interval=60, mode="memory")
        task = asyncio.create_task(s.refresh(P, self.ref))
        await asyncio.sleep(0.001)
        self.cli.user = "corp:user2"
        with self.assertRaises(Error):
            await task
        self.assertFalse(s.memory)
        self.assertFalse(s.listing(P)["watches"])

    async def test_backoff_revoke(self):
        s = self.store
        base = await s.refresh(P, self.ref, interval=60, mode="memory")
        self.cli.failure = Error("限流", retry=333)
        with self.assertRaises(Error), patch("watches.time.time", return_value=1000):
            await s.refresh(P, self.ref)
        row = s.listing(P)["watches"][0]
        self.assertEqual(row["observedId"], base["observedId"])
        self.assertEqual(row["nextCheck"], 1333)
        self.cli.failure = Error("无权限", "denied")
        with self.assertRaises(Error):
            await s.refresh(P, self.ref)
        self.assertFalse(s.memory)
        self.assertFalse(s.listing(P)["watches"])

    async def test_versions(self):
        self.assertTrue((await compare(self.cli, P, NODE, 0, 2))["changed"])
        self.cli.fallback = True
        for v in (0, 1):
            with self.assertRaises(Error):
                await compare(self.cli, P, NODE, v, 2)
        self.cli.body = ""
        with self.assertRaises(Error):
            await snapshot(self.cli, P, NODE)
        self.assertTrue(difference("a" * 500, "b")["truncated"])

    def test_errors(self):
        for raw in [b"not-json", b'{"error":{"message":"secret"}}', b"null"]:
            with self.assertRaises(Error) as ctx:
                decode(raw)
            self.assertNotIn("secret", str(ctx.exception))

    async def test_transport(self):
        cli = DWS()
        cli.exe = None
        with self.assertRaises(Error):
            await cli.identity()
        script = self.home / "dws"
        script.write_text("#!" + sys.executable + '\nprint("a"*1000000)\n')
        script.chmod(0o700)
        cli.exe = str(script)
        with patch("dws.LIMIT", 128), self.assertRaisesRegex(Error, "过大"):
            await asyncio.wait_for(cli.call("info", P, node=NODE), 3)
        script.write_text("#!" + sys.executable + "\nimport time\ntime.sleep(30)\n")
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(cli.call("info", P, node=NODE), 0.1)


FAKE = r"""
import sys,json
args=sys.argv[1:]
assert '--timeout=10' in args and '--format=json' in args
if args[:3]==['auth','status','--readonly']:
    data={'corpId':'corp','userId':'user','loggedIn':True}
else:
    assert '--profile=corp:user' in args
    if args[:2]==['doc','info']:
        data={'extension':'adoc','title':'sample'}
    elif args[:2]==['doc','read']:
        data={'markdown':'secret-fixture','historyVersion':0}
        if '--content-format=jsonml' in args:
            data={'jsonml':json.dumps(['fragment',{},['h1',{'uuid':'a'},'Head'],['p',{},'text'],['h1',{'uuid':'b'},'Private']])}
    elif args[:2]==['doc','version']:
        data={'versions':[{'version':0}]}
    else:
        assert args[0]=='drive'
        if args[1]=='+search-docs':
            assert '--query=--output=/tmp/never' in args and '--output' not in args
        data={'items':[{'nodeId':'A'*32,'extension':'adoc'}]}
print(json.dumps({'data':data}))
"""


class Protocol(unittest.IsolatedAsyncioTestCase):
    async def test_stdio(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for src in ROOT.glob("*.py"):
                shutil.copy(src, folder)
            (folder / "ui").mkdir()
            (folder / "ui/index.html").write_text("<body>fixture</body>")
            exe = folder / "dws"
            exe.write_text("#!" + sys.executable + "\n" + FAKE)
            exe.chmod(0o700)
            params = StdioServerParameters(
                command=sys.executable,
                args=["-B", str(folder / "server.py")],
                env={
                    "PATH": tmp,
                    "DINGDOCS_HOME": tmp,
                    "DINGDOCS_PROFILE": "corp:user",
                },
            )
            async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
                await client.initialize()
                tools = {t.name: t for t in (await client.list_tools()).tools}
                self.assertEqual(len(tools), 12)
                self.assertEqual(
                    tools["read_document"].meta["ui"]["visibility"], ["app"]
                )
                resource = await client.read_resource("ui://dingdocs/app.html")
                self.assertIn("fixture", resource.contents[0].text)

                async def call(name, **args):
                    result = await client.call_tool(name, args)
                    self.assertFalse(result.isError, result.content)
                    self.assertNotIn("secret-fixture", result.content[0].text)
                    return result.structuredContent

                self.assertTrue((await call("show_workspace"))["connected"])
                doc = await call("open_document", url=URL + "?token=drop")
                self.assertEqual(doc["url"], URL)
                ref = doc["documentRef"]
                result = await client.call_tool("open_document", {"url": URL})
                self.assertEqual(result.meta["io.ginno/previewInstanceId"], ref)
                self.assertEqual(
                    (await call("read_document", documentRef=ref, scope="full"))[
                        "markdown"
                    ],
                    "secret-fixture",
                )
                self.assertEqual(
                    (await call("read_section", documentRef=ref, blockId="a"))["text"],
                    "Head\ntext",
                )
                await call("search_documents", query="--output=/tmp/never")
                await call("recent_documents")
                await call("watch_document", documentRef=ref)
                await call("list_watches")
                delta = await call("get_document_changes", documentRef=ref)
                await call(
                    "mark_as_read", documentRef=ref, observedId=delta["observedId"]
                )
                await call(
                    "compare_versions", documentRef=ref, fromVersion=0, toVersion=0
                )
                await call("unwatch_document", documentRef=ref, clearBaseline=True)
