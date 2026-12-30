#!/usr/bin/env python3
"""Add new publications to _bibliography/papers.bib.

Looks up works for an ORCID iD in ORCID and OpenAlex, plus articles in The
Conversation by author name, and takes the details of any that are not listed
from Crossref. Papers and preprints go at the top of the file and Conversation
articles at the end, so they show below the papers of the same year.
Existing entries are never changed. Needs only the Python standard library.

    python3 bin/update_publications.py --dry-run
"""

import argparse
import difflib
import html
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
USER_AGENT = "publication-list-updater/1.0"
CONVERSATION = "10.64628"  # DOI prefix of The Conversation
SIMILAR = 0.9  # how alike two titles must be to count as the same work


class SourceError(Exception):
    """A service could not be reached or gave an unusable answer."""


# --- fetching ---------------------------------------------------------------


def get_json(url, attempts=5):
    """Return parsed JSON, or None if the record does not exist (404)."""
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            problem = f"HTTP {error.code}"
            if error.code != 429 and error.code < 500:
                break
        except (OSError, ValueError) as error:
            problem = str(error)
        if attempt < attempts - 1:
            time.sleep(2**attempt)
    raise SourceError(f"{url}: {problem}")


def orcid_dois(orcid):
    data = get_json(f"https://pub.orcid.org/v3.0/{orcid}/works")
    if data is None:
        raise SourceError(f"ORCID has no record {orcid}")
    return {
        clean_doi(ext["external-id-value"])
        for group in data["group"]
        for ext in group["external-ids"]["external-id"]
        if ext["external-id-type"] == "doi"
        and ext.get("external-id-relationship") in (None, "self")
    }


def openalex_dois(orcid):
    found, cursor = set(), "*"
    while cursor:
        query = urllib.parse.urlencode(
            {
                "filter": f"author.orcid:{orcid}",
                "per-page": 200,
                "select": "doi",
                "cursor": cursor,
            }
        )
        data = get_json(f"https://api.openalex.org/works?{query}")
        if data is None:
            raise SourceError("OpenAlex returned nothing")
        found |= {clean_doi(work["doi"]) for work in data["results"] if work["doi"]}
        cursor = data["meta"].get("next_cursor") if data["results"] else None
    return found


def conversation_dois(first_name, last_name):
    query = urllib.parse.urlencode(
        {
            "filter": f"prefix:{CONVERSATION}",
            "query.author": f"{first_name} {last_name}",
            "rows": 100,
            "select": "DOI,author",
        }
    )
    data = get_json(f"https://api.crossref.org/works?{query}")
    if data is None:
        raise SourceError("Crossref search returned nothing")
    return {
        clean_doi(work["DOI"])
        for work in data["message"]["items"]
        if any(is_me(author, last_name, first_name) for author in work.get("author", []))
    }


def crossref(doi):
    data = get_json(f"https://api.crossref.org/works/{urllib.parse.quote(doi)}")
    return data and data["message"]


# --- text -------------------------------------------------------------------


def clean_doi(value):
    value = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", value.strip(), flags=re.I)
    return value.lower()


def plain(value):
    """Strip markup and make text safe inside a braced BibTeX value."""
    value = re.sub(r"<jats:title>\s*Abstract\s*</jats:title>", " ", value or "", flags=re.I)
    value = re.sub(r"<(\w+:)?(tex-math|annotation)\b.*?</\1?\2>", " ", value, flags=re.S)
    value = html.unescape(re.sub(r"<[^>]+>", "", value))
    value = re.sub(r"[{}\\]", "", value).replace("&", r"\&")
    return " ".join(value.split())


def simple(value):
    """Reduce a title or journal name to bare lower-case letters and digits."""
    value = re.sub(r"\\[\"'`^~=.]|\\[a-zA-Z]+\s?|[{}]", "", value)
    value = unicodedata.normalize("NFKD", value)
    return re.sub(r"[^a-z0-9]", "", value.lower())


def same_title(a, b):
    a, b = simple(a), simple(b)
    if not a or not b:
        return False
    shorter, longer = sorted((a, b), key=len)
    if len(shorter) > 40 and shorter in longer:
        return True
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= SIMILAR


# --- the .bib file ----------------------------------------------------------


def read_entries(text):
    """Return the fields of every entry. Only used for comparing."""
    entries = []
    for start in re.finditer(r"^[ \t]*@(\w+)\s*\{\s*([^,\s]+)\s*,", text, re.M):
        if start[1].lower() in ("string", "comment", "preamble"):
            continue
        fields, position = {"key": start[2]}, start.end()
        while field := re.compile(r"[\s,]*([\w-]+)\s*=\s*").match(text, position):
            value, position = read_value(text, field.end())
            fields[field[1].lower()] = " ".join(value.split())
        entries.append(fields)
    return entries


def read_value(text, position):
    opening = text[position : position + 1]
    if opening not in ("{", '"'):
        bare = re.compile(r"[^,}\n]*").match(text, position)
        return bare[0].strip(), bare.end()
    depth, index = 0, position
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        closed = char == "}" if opening == "{" else char == '"' and index > position
        if closed and depth == 0:
            return text[position + 1 : index], index + 1
        index += 1
    raise ValueError(f"papers.bib: unclosed value near {text[position : position + 60]!r}")


def insert_entries(text, top, end):
    """Add entries above the first existing one and at the end of the file."""
    first = re.search(r"^[ \t]*@(?!string\b)\w+\s*\{", text, re.M | re.I)
    position = first.start() if first else len(text)
    text = text[:position] + "".join(entry + "\n\n" for entry in top) + text[position:]
    if end:
        text += ("" if text.endswith("\n") else "\n") + "\n" + "\n\n".join(end) + "\n"
    return text


def is_me(author, last_name, first_name):
    family, given = simple(author.get("family") or ""), simple(author.get("given") or "")
    return family == simple(last_name) and given[:5] == simple(first_name)[:5]


def kind_of(work):
    """Return "article", "preprint", "conversation", or None for anything else."""
    if work["type"] == "journal-article":
        return "article"
    if work["type"] == "posted-content":
        if work["DOI"].lower().startswith(CONVERSATION + "/"):
            return "conversation"
        if work.get("subtype") == "preprint":
            return "preprint"
    return None


def venue(work):
    kind = kind_of(work)
    if kind == "conversation":
        return "The Conversation"
    if kind == "preprint":
        host = (work.get("institution") or [{}])[0].get("name") or work.get("publisher")
        return f"{plain(host)} (preprint)"
    return plain((work.get("container-title") or [""])[0])


def format_authors(work, last_name, first_name):
    names = []
    for author in work.get("author", []):
        if not author.get("family"):
            names.append("{" + plain(author.get("name")) + "}")
            continue
        family, given = plain(author["family"]), plain(author.get("given"))
        # The theme only highlights the name when it is spelled as in _config.yml.
        if is_me(author, last_name, first_name):
            given = first_name
        names.append(f"{family}, {given}" if given else family)
    return " and ".join(names)


def format_entry(work, used_keys, last_name, first_name):
    title = plain(work["title"][0])
    year = str(work["issued"]["date-parts"][0][0])
    authors = work.get("author") or [{}]
    lead = simple(authors[0].get("family") or authors[0].get("name") or "") or "unknown"
    words = [simple(word) for word in re.split(r"[\s\-–—/]+", title)]
    word = next((w for w in words if w not in ("a", "an", "the", "on", "")), "paper")
    base = key = f"{lead}{year}{word}"
    suffix = ord("b")
    while key.lower() in used_keys:
        key, suffix = base + chr(suffix), suffix + 1
    used_keys.add(key.lower())

    fields = {
        "title": "{" + title + "}",
        "author": format_authors(work, last_name, first_name),
        "journal": venue(work),
        "volume": work.get("volume"),
        "number": work.get("issue"),
        "pages": (work.get("page") or work.get("article-number") or "").replace("-", "--"),
        "year": year,
        "publisher": plain(work.get("publisher")),
        "doi": work["DOI"],
        "html": f"https://doi.org/{work['DOI']}",
        "altmetric": "true",  # the theme looks the score up by DOI
        "dimensions": "true" if kind_of(work) != "conversation" else None,
        "abstract": re.sub(r"^Abstract[.:]\s*", "", plain(work.get("abstract"))),
    }
    lines = [f"  {name}={{{value}}}" for name, value in fields.items() if value]
    return f"@article{{{key},\n" + ",\n".join(lines) + "\n}"


# --- putting it together ----------------------------------------------------


def find_new(dois, entries, ignored, fetch=crossref):
    """Return (work, earlier versions already listed) for everything to add."""
    known = {clean_doi(entry["doi"]) for entry in entries if entry.get("doi")}
    works = {"article": [], "preprint": [], "conversation": []}
    for doi in sorted(dois - known - ignored):
        work = fetch(doi)
        # Datasets and theses are not in Crossref. Conference abstracts,
        # supplements and peer reviews are, but have no kind here.
        if work and work.get("title") and kind_of(work):
            works[kind_of(work)].append(work)

    def listed_as(work):
        title = work["title"][0]
        return [entry for entry in entries if same_title(title, entry.get("title", ""))]

    new = []
    for work in works["article"]:
        alike = listed_as(work)
        if any(simple(entry.get("journal", "")) == simple(venue(work)) for entry in alike):
            continue  # already listed, just without its DOI
        new.append((work, alike))
    for work in works["preprint"]:
        published = {
            clean_doi(link["id"]) for link in work.get("relation", {}).get("is-preprint-of", [])
        }
        if published & (known | dois) or listed_as(work):
            continue  # the published version, or the preprint itself, is listed
        if any(same_title(work["title"][0], other["title"][0]) for other, _ in new):
            continue  # being added in its published form, or as another version
        new.append((work, []))
    new += [(work, []) for work in works["conversation"] if not listed_as(work)]
    return sorted(new, key=lambda pair: pair[0]["issued"]["date-parts"][0], reverse=True)


def write_summary(new, warnings):
    lines = [f"Found {len(new)} new publication(s)."]
    headings = {
        "article": "Journal articles",
        "preprint": "Preprints",
        "conversation": "The Conversation",
    }
    for kind, heading in headings.items():
        group = [pair for pair in new if kind_of(pair[0]) == kind]
        if group:
            lines += ["", f"**{heading}**", ""]
        for work, alike in group:
            title, year = plain(work["title"][0]), work["issued"]["date-parts"][0][0]
            lines.append(f"- [ ] {title}. {venue(work)}, {year}. https://doi.org/{work['DOI']}")
            for entry in alike:
                lines.append(
                    f"  - Looks like the published version of `{entry['key']}`, which is"
                    " already in the list. You may want to delete that older entry."
                )
    lines += [
        "",
        "**Before merging**",
        "",
        "- Check that each one is yours: OpenAlex sometimes credits the wrong author, and"
        " Conversation articles are matched by name.",
        "- Optional extras to add by hand: `pdf`, `preview`, `selected`.",
        "- To leave a paper out for good, delete its entry and add its DOI to"
        " `.github/publications-ignore.txt`, both in this pull request.",
        "",
        "Merging rebuilds the site. No existing entries were changed.",
    ]
    lines += [f"\n> Warning: {warning}" for warning in warnings]
    return "\n".join(lines) + "\n"


def read_config(path):
    text = path.read_text(encoding="utf-8")

    def setting(pattern):
        match = re.search(pattern, text, re.M)
        if not match:
            sys.exit(f"Could not find {pattern!r} in {path}")
        return match[1].strip()

    return (
        setting(r"^orcid_id:\s*([\dX-]+)"),
        setting(r"^\s+last_name:\s*\[([^\],]+)"),
        setting(r"^\s+first_name:\s*\[([^\],]+)"),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print, but change nothing")
    parser.add_argument("--summary", type=Path, help="write the pull request text here")
    parser.add_argument("--bib", type=Path, default=ROOT / "_bibliography/papers.bib")
    args = parser.parse_args()

    orcid, last_name, first_name = read_config(ROOT / "_config.yml")
    text = args.bib.read_bytes().decode("utf-8")
    entries = read_entries(text)
    ignore_file = ROOT / ".github/publications-ignore.txt"
    ignored = set()
    if ignore_file.exists():
        for line in ignore_file.read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                ignored.add(clean_doi(line.split()[0]))

    dois, warnings = set(), []
    sources = {
        "ORCID": lambda: orcid_dois(orcid),
        "OpenAlex": lambda: openalex_dois(orcid),
        "The Conversation search": lambda: conversation_dois(first_name, last_name),
    }
    for name, fetch in sources.items():
        try:
            dois |= fetch()
        except SourceError as error:
            warnings.append(f"{name} was unavailable, so this list may be incomplete ({error})")
            print(warnings[-1], file=sys.stderr)
    if len(warnings) == len(sources):
        sys.exit("No source could be reached; nothing was changed.")

    new = find_new(dois, entries, ignored)
    print(f"{len(entries)} entries listed, {len(dois)} DOIs found, {len(new)} to add")
    if not new:
        return
    used_keys = {entry["key"].lower() for entry in entries}
    top, end = [], []
    for work, _ in new:
        entry = format_entry(work, used_keys, last_name, first_name)
        (end if kind_of(work) == "conversation" else top).append(entry)
    summary = write_summary(new, warnings)
    if args.dry_run:
        print("\n" + "\n\n".join(top + end) + "\n\n" + summary)
        return
    args.bib.write_bytes(insert_entries(text, top, end).encode("utf-8"))
    if args.summary:
        args.summary.write_text(summary, encoding="utf-8")


if __name__ == "__main__":
    main()
