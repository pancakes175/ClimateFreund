#!/usr/bin/env python3
"""Add news stories that mention Mandy Freund to _data/in_the_media.yml.

Searches Google News in several languages. Other people share the name, so a
story is only added if its headline has a climate word in it. Existing entries
are never changed. Needs only the Python standard library.

    python3 bin/update_media.py --dry-run
"""

import argparse
import json
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree
from email.utils import parsedate_to_datetime
from pathlib import Path

MEDIA_FILE = Path(__file__).resolve().parent.parent / "_data/in_the_media.yml"
SEARCH = '"Mandy Freund"'
EDITIONS = ["AU:en", "US:en", "DE:de", "ES:es", "FR:fr", "BR:pt-419", "IT:it"]

# Starts of words, without accents, in the languages searched.
TOPICS = re.compile(
    r"\b(el nino|la nina|enso\b|clima|klima|global warming|warming|erwarm|rechauff|aqueci"
    r"|calenta|riscald|drought|durre|sommerdurre|sequia|secheresse|seca\b|siccita|rainfall"
    r"|flood|heatwave|hitzewelle|temperatur|tree.ring|baumring|coral record)"
)
# Not news coverage: papers, own articles (listed as publications), press offices.
SKIP = ("wiley.com", "nature.com", "sciencedirect.com", "copernicus.org", "iop.org",
        "theconversation.com", "unimelb.edu.au", "monash.edu", "imdb.com")  # fmt: skip
OUTLETS = {
    "abc.net.au": "ABC News",
    "spiegel.de": "Der Spiegel",
    "mdr.de": "MDR",
    "agrarheute.com": "agrarheute",
    "geo.fr": "GEO",
}


def fetch(edition):
    country, language = edition.split(":")
    query = urllib.parse.urlencode(
        {"q": SEARCH, "hl": language, "gl": country, "ceid": edition}
    )
    request = urllib.request.Request(
        f"https://news.google.com/rss/search?{query}", headers={"User-Agent": "media-list-updater/1.0"}
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def simple(text):
    text = unicodedata.normalize("NFKD", text)
    text = "".join(char for char in text if not unicodedata.combining(char))
    return " ".join(text.lower().replace("-", " ").split())


def matches(domain, table):
    return next((name for name in table if domain == name or domain.endswith("." + name)), None)


def read_feed(feed):
    stories = []
    for item in ElementTree.fromstring(feed).iter("item"):
        source = item.find("source")
        outlet, link = (source.text or "").strip(), item.findtext("link") or ""
        domain = urllib.parse.urlparse(source.get("url", "")).hostname or ""
        title = " ".join((item.findtext("title") or "").split()).removesuffix(f" - {outlet}")
        if not title or not link.startswith("https://") or matches(domain, SKIP):
            continue
        if not TOPICS.search(simple(title)):
            continue
        stories.append(
            {
                "date": parsedate_to_datetime(item.findtext("pubDate")).date().isoformat(),
                "outlet": OUTLETS.get(matches(domain, OUTLETS), outlet),
                "title": title,
                "url": link,
            }
        )
    return stories


def identity(story):
    return simple(story["outlet"]), re.sub(r"[^a-z0-9]", "", simple(story["title"]))


def read_listed(text):
    """Return (outlet, title) of every entry already in the file."""
    listed = set()
    for block in re.split(r"^- ", text, flags=re.M)[1:]:
        fields = {}
        for name, value in re.findall(r"^\s*(outlet|title):\s*(.+?)\s*$", block, re.M):
            try:
                fields[name] = str(json.loads(value))
            except ValueError:
                fields[name] = value.strip("'\"")
        if len(fields) == 2:
            listed.add(identity(fields))
    return listed


def add_stories(text, stories):
    def quoted(value):
        return json.dumps(value, ensure_ascii=False)

    blocks = "".join(
        f"- date: {story['date']}\n  outlet: {quoted(story['outlet'])}\n"
        f"  title: {quoted(story['title'])}\n  url: {quoted(story['url'])}\n\n"
        for story in stories
    )
    first = re.search(r"^- ", text, re.M)
    position = first.start() if first else len(text)
    return text[:position] + blocks + text[position:]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print, but change nothing")
    parser.add_argument("--file", type=Path, default=MEDIA_FILE)
    args = parser.parse_args()

    text = args.file.read_text(encoding="utf-8")
    seen, new, failed = read_listed(text), [], 0
    for number, edition in enumerate(EDITIONS):
        if number:
            time.sleep(2)
        try:
            stories = read_feed(fetch(edition))
        except (OSError, ElementTree.ParseError) as error:
            failed += 1
            print(f"{edition}: search failed ({error})", file=sys.stderr)
            continue
        for story in stories:
            if identity(story) not in seen:
                seen.add(identity(story))
                new.append(story)
    if failed == len(EDITIONS):
        sys.exit("Every search failed, so nothing was changed. Google may be blocking them.")

    new.sort(key=lambda story: story["date"], reverse=True)
    for story in new:
        print(f"{story['date']}  {story['outlet']}: {story['title']}")
    print(f"{len(new)} new")
    if new and not args.dry_run:
        args.file.write_text(add_stories(text, new), encoding="utf-8")


if __name__ == "__main__":
    main()
