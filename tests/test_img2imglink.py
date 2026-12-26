"""
Created on 2026-12-26

offline tests for img2imglink

@author: wf
"""

from basemkit.basetest import Basetest

from mwstools_backend.img2imglink import Img2ImgLink, convert, img_to_imglink, main


class FakePage:
    """a page that records its edits"""

    def __init__(self, text):
        self.content = text
        self.edits = []

    def text(self):
        return self.content

    def edit(self, text, summary):
        self.edits.append((text, summary))


class FakeClient:
    """a wiki client with pages in memory"""

    def __init__(self, texts):
        self.pages = {title: FakePage(text) for title, text in texts.items()}

    def get_site(self):
        return self

    def get_page(self, title):
        return self.pages[title]

    def post(self, _action, titles, **_kwargs):
        pages = {}
        for i, title in enumerate(titles.split("|")):
            slots = {"main": {"*": self.pages[title].content}}
            pages[str(i)] = {"title": title, "revisions": [{"slots": slots}]}
        return {"query": {"pages": pages}}


class TestImg2ImgLink(Basetest):
    """
    test the conversion of raw img tags
    """

    def test_tags(self):
        """test single tags"""
        for img, expected in [
            (
                "<img src='http://e.org/a.png' width='100px'/>",
                "<imgLink src='http://e.org/a.png' width=\"100\"/>",
            ),
            ('<img src="a.png" alt="">', '<imgLink src="a.png" alt=""/>'),
            ("<IMG src=http://e.org/a.png />", '<imgLink src="http://e.org/a.png"/>'),
            (
                "<img src='{{{1}}}' width='{{{width|100}}}px'></img>",
                "<imgLink src='{{{1}}}' width=\"{{{width|100}}}\"/>",
            ),
            ("<img src='a.png' style='float:left'/>", None),
            ("<img src='a.png' width='50%'/>", None),
            ("<img alt='x'/>", None),
            ("<img src='a.png' {{{more}}}/>", None),
        ]:
            with self.subTest(img=img):
                self.assertEqual(expected, img_to_imglink(img)[0])

    def test_protected(self):
        """test that examples and comments are left alone"""
        img = "<img src='a.png'/>"
        for text in [
            f"<pre>{img}</pre>",
            f"<nowiki>{img}</nowiki>",
            f"<source lang='html'>{img}</source>",
            f"<!-- {img} -->",
            f"<html>{img}</html>",
        ]:
            with self.subTest(text=text):
                self.assertEqual(text, convert(text).text)
        self.assertEqual(1, len(convert(f"<nowiki/>{img}").converted))

    def test_parameters(self):
        """test that template parameters are converted on request only"""
        text = "{{Video|file=<img src='a.png'/>}} <img src='b.png'/>"
        conversion = convert(text)
        self.assertEqual(1, len(conversion.converted))
        self.assertEqual("in template parameter", conversion.skipped[0][1])
        self.assertEqual(2, len(convert(text, in_parameters=True).converted))

    def test_idempotent(self):
        """test that a second conversion changes nothing"""
        once = convert("a <img src='a.png'/> b").text
        self.assertEqual("a <imgLink src='a.png'/> b", once)
        self.assertEqual(once, convert(once).text)

    def test_work(self):
        """test dry-run and limit"""
        client = FakeClient({f"P{i}": "<img src='a.png'/>" for i in range(5)})
        titles = list(client.pages)
        for run, limit, expected in [(False, 5, 0), (True, 2, 2)]:
            with self.subTest(run=run):
                worker = Img2ImgLink(client)
                saved = worker.work(titles, limit, run, "test", verbose=False)
                edits = sum(len(page.edits) for page in client.pages.values())
                self.assertEqual((expected, expected), (saved, edits))

    def test_limit(self):
        """test that a mass edit is refused"""
        with self.assertRaises(SystemExit):
            main(["--wiki", "x", "--titles", "x", "--limit", "1000", "--run"])
