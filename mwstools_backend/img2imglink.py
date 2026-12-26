"""
Created on 2026-12-26

img2imglink - propose and apply the replacement of raw img tags by imgLink

MediaWiki 1.42.0 removed $wgAllowImageTag, see
https://www.mediawiki.org/wiki/Manual:$wgAllowImageTag - a raw img tag in wikitext
is shown as text. The imgLink tag of https://github.com/BITPlan/ImageLink (0.2.2
or later for alt) is the replacement.

Only what imgLink can express is converted, everything else is reported:
  - img tags with attributes imgLink does not have, e.g. style or class
  - img tags in template parameters: the value may be stored by Semantic MediaWiki
  - pre, nowiki, source, syntaxhighlight, html and comments are left alone

Dry-run by default: --run saves, never more than --limit pages.

@author: wf
"""

import re
import sys
from argparse import ArgumentParser
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

INVENTORY_SQL = """select page_namespace, page_title from page
join slots on slot_revision_id=page_latest
join content on content_id=slot_content_id
join text on old_id=cast(substring(content_address,4) as unsigned)
where old_text regexp '<img[[:space:]]'"""

PROTECTED = re.compile(
    r"<!--.*?-->|<(pre|nowiki|source|syntaxhighlight|html|imgLink)\b[^>]*(?<!/)>"
    r".*?</\1\s*>",
    re.DOTALL | re.IGNORECASE,
)
IMG = re.compile(
    r"<img\s((?:\"[^\"]*\"|'[^']*'|[^>\"'])*)>(?:\s*</img>)?", re.IGNORECASE
)
ATTR = re.compile(r"\s*([a-zA-Z-]+)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s\"'>]+)")
SUPPORTED = ("src", "title", "alt", "width", "height")
SIZE = re.compile(r"(\d+|\{\{.*\}\})\s*(?:px)?", re.DOTALL)
MAX_LIMIT = 50


@dataclass
class Conversion:
    """
    result of converting the wikitext of one page
    """

    text: str
    converted: List[Tuple[str, str]] = field(default_factory=list)
    skipped: List[Tuple[str, str]] = field(default_factory=list)


def img_to_imglink(img_tag: str) -> Tuple[Optional[str], str]:
    """
    convert a single img tag

    Returns:
        tuple: the imgLink tag and "" or None and the reason for not converting
    """
    match = IMG.fullmatch(img_tag)
    if not match:
        return None, "not a complete img tag"
    rest = match.group(1).rstrip().rstrip("/").rstrip()
    attrs: Dict[str, str] = {}
    pos = 0
    while pos < len(rest):
        attr = ATTR.match(rest, pos)
        if not attr:
            return None, "attributes not understood"
        name = attr.group(1).lower()
        if name not in SUPPORTED:
            return None, f"attribute {name}"
        if name in attrs:
            return None, f"duplicate attribute {name}"
        attrs[name] = attr.group(2)
        pos = attr.end()
    if "src" not in attrs:
        return None, "no src"
    for name in ("width", "height"):
        if name in attrs:
            value = attrs[name].strip("\"'").strip()
            size = SIZE.fullmatch(value)
            if not size:
                return None, f"{name} is not in pixels"
            attrs[name] = f'"{size.group(1)}"'
    parts = []
    for name, value in attrs.items():
        if value[0] not in "\"'":
            value = f'"{value}"'
        parts.append(f"{name}={value}")
    return f"<imgLink {' '.join(parts)}/>", ""


def in_template_parameter(text: str, pos: int) -> bool:
    """
    check whether pos is within an open template call or parser function
    """
    before = PROTECTED.sub("", text[:pos])
    return before.count("{{") > before.count("}}")


def convert(text: str, in_parameters: bool = False) -> Conversion:
    """
    convert the raw img tags of a page

    Parameters:
        text (str): the wikitext
        in_parameters (bool): if True convert img tags in template parameters, too
    """
    protected = [match.span() for match in PROTECTED.finditer(text)]
    result = Conversion(text=text)
    parts = []
    last = 0
    for match in IMG.finditer(text):
        start, end = match.span()
        if any(p_start <= start < p_end for p_start, p_end in protected):
            continue
        img_tag = match.group(0)
        if not in_parameters and in_template_parameter(text, start):
            result.skipped.append((img_tag, "in template parameter"))
            continue
        img_link, reason = img_to_imglink(img_tag)
        if img_link is None:
            result.skipped.append((img_tag, reason))
            continue
        result.converted.append((img_tag, img_link))
        parts.append(text[last:start])
        parts.append(img_link)
        last = end
    parts.append(text[last:])
    result.text = "".join(parts)
    return result


class Img2ImgLink:
    """
    convert a list of pages of one wiki
    """

    def __init__(self, client, in_parameters: bool = False):
        self.client = client
        self.in_parameters = in_parameters
        self.states: Counter = Counter()
        self.reasons: Counter = Counter()

    def fetch(self, titles: List[str]) -> Dict[str, str]:
        """
        read the wikitext of up to 50 pages with one request
        """
        response = self.client.get_site().post(
            "query",
            titles="|".join(titles),
            prop="revisions",
            rvprop="content",
            rvslots="main",
        )
        texts = {}
        for page in response["query"]["pages"].values():
            if "revisions" in page:
                texts[page["title"]] = page["revisions"][0]["slots"]["main"]["*"]
        return texts

    def state_of(self, conversion: Conversion) -> str:
        """
        classify a page
        """
        if conversion.converted and conversion.skipped:
            return "partly"
        if conversion.converted:
            return "complete"
        if conversion.skipped:
            return "manual"
        return "nothing to do"

    def work(
        self,
        titles: List[str],
        limit: int,
        run: bool,
        summary: str,
        verbose: bool = True,
    ) -> int:
        """
        report all titles, with run save the first limit convertible pages

        Returns:
            int: the number of pages saved
        """
        saved = 0
        for index in range(0, len(titles), 50):
            for title, text in self.fetch(titles[index : index + 50]).items():
                conversion = convert(text, self.in_parameters)
                state = self.state_of(conversion)
                self.states[state] += 1
                for _img, reason in conversion.skipped:
                    self.reasons[reason] += 1
                if verbose:
                    print(f"{state}: {title}")
                    for old, new in conversion.converted:
                        print(f"  - {old}\n  + {new}")
                    for old, reason in conversion.skipped:
                        print(f"  ! {reason}: {old}")
                if run and conversion.converted and saved < limit:
                    self.save(title, summary)
                    saved += 1
            if run and saved >= limit:
                break
        return saved

    def save(self, title: str, summary: str):
        """
        convert the current text of the page and save it - an edit made
        meanwhile leads to an edit conflict and is not overwritten
        """
        page = self.client.get_page(title)
        conversion = convert(page.text(), self.in_parameters)
        page.edit(conversion.text, summary)
        print(f"saved: {title}")


def main(argv: Optional[List[str]] = None) -> int:
    """
    command line entry point
    """
    parser = ArgumentParser(description="replace raw img tags by imgLink")
    parser.add_argument("--wiki", help="wiki id as configured with wikiuser")
    parser.add_argument("--titles", help="file with one page title per line")
    parser.add_argument(
        "--limit",
        type=int,
        default=10,
        help=f"pages to save with --run, at most {MAX_LIMIT} [default: %(default)s]",
    )
    parser.add_argument("--run", action="store_true", help="save [default: dry-run]")
    parser.add_argument(
        "--in-parameters",
        action="store_true",
        help="also convert img tags in template parameters",
    )
    parser.add_argument("--counts", action="store_true", help="show only the counts")
    parser.add_argument("--summary", default="raw img to imgLink", help="edit summary")
    parser.add_argument("--sql", action="store_true", help="show the inventory query")
    args = parser.parse_args(argv)
    if args.sql:
        print(INVENTORY_SQL)
        return 0
    if not args.wiki or not args.titles:
        parser.error("--wiki and --titles are needed")
    if not 1 <= args.limit <= MAX_LIMIT:
        parser.error(f"--limit must be between 1 and {MAX_LIMIT}")
    with open(args.titles, encoding="utf-8") as titles_file:
        titles = [line.strip() for line in titles_file if line.strip()]
    from wikibot3rd.wikiclient import WikiClient

    client = WikiClient.of_wiki_id(args.wiki)
    if client.needs_login() and not client.login():
        print(f"login to {args.wiki} failed", file=sys.stderr)
        return 1
    worker = Img2ImgLink(client, args.in_parameters)
    saved = worker.work(
        titles, args.limit, args.run, args.summary, verbose=not args.counts
    )
    print(f"pages: {dict(worker.states)}")
    print(f"img tags not converted: {dict(worker.reasons.most_common())}")
    print(f"{saved} pages saved" if args.run else "dry-run, nothing saved")
    return 0


if __name__ == "__main__":
    sys.exit(main())
