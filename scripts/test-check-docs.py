#!/usr/bin/env python3
"""Exercise the docs page check on fixtures, with no network."""
import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location("check_docs", Path(__file__).with_name("check-docs.py"))
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

PACKAGE = "github.com/iyilang/db"
MODULE = "db"
PUBLIC = "fn open(url : String) : Database"
PROTECTED = "fn lock(key : String) : Nil"
ESCAPED = "impl Sorted(T) where T < Comparable"
PRIVATE = "fn secret_helper(token : String) : Nil"

exports = {
    "package": PACKAGE,
    "compiler": "0.22.0",
    "modules": [{
        "module": MODULE,
        "api": {
            "functions": [
                {"name": "open", "rendered": PUBLIC},
                {"name": "lock", "visibility": "protected", "rendered": PROTECTED},
                {"name": "secret_helper", "visibility": "private", "rendered": PRIVATE},
            ],
            "types": [{"name": "Database", "kind": "class", "visibility": "public", "methods": [
                {"name": "hidden", "visibility": "private", "rendered": "fn hidden : Nil"},
            ]}],
            "impls": [{"rendered": ESCAPED}],
            "module": MODULE,
            "interface_hash": "abc",
        },
    }],
}

METADATA = """<title>db v0.5.0 · packs</title>
<meta name="description" content="Open a database connection.">
<meta property="og:title" content="db v0.5.0">
<link rel="canonical" href="https://iyi-packs.web.app/github.com/iyilang/db/db">
<script type="application/ld+json">{"@context": "https://schema.org", "@type": "APIReference"}</script>"""


def page(body, metadata=METADATA):
    return f"<!doctype html><html><head>{metadata}</head><body>{body}</body></html>"


GOOD_BODY = (
    '<pre><span class="kw">fn</span> open(url : String) : Database</pre>'
    '<pre><span class="kw">fn</span> lock(key : String) : Nil <span class="badge">protected</span></pre>'
    '<pre><span class="kw">impl</span> Sorted(T) <span class="kw">where</span> T &lt; Comparable</pre>'
)


def failures(html):
    return check.problems(exports, html, PACKAGE, MODULE)


assert failures(page(GOOD_BODY)) == [], failures(page(GOOD_BODY))

# A signature dropped from the page fails, even though the rest is present.
assert any("fn open" in reason for reason in failures(page(GOOD_BODY.replace("open(url : String) : Database", "open"))))
assert any("fn lock" in reason for reason in failures(page(GOOD_BODY.replace("lock(key : String) : Nil", ""))))

# A private signature may be absent, so its absence is not a failure.
assert not any("secret_helper" in reason or "hidden" in reason for reason in failures(page(GOOD_BODY)))

# A signature that appears only in the JSON-LD script does not count as page text.
only_in_script = page(GOOD_BODY.replace("open(url : String) : Database", ""),
                      METADATA.replace('"@type": "APIReference"}', '"@type": "APIReference", "name": "fn open(url : String) : Database"}'))
assert any("fn open" in reason for reason in failures(only_in_script))

# Entities decode before comparison, and tags split a signature without losing its text.
split = page('<pre><span class="kw">fn</span> open(url : String) <span>: Database</span></pre>'
             '<pre><span class="kw">fn</span> lock(key : String) : Nil</pre>'
             '<pre>impl Sorted(T) where T &#60; Comparable</pre>')
assert failures(split) == [], failures(split)

# Each metadata requirement fails on its own.
assert any("title" in r for r in failures(page(GOOD_BODY, METADATA.replace("<title>db v0.5.0 · packs</title>", ""))))
assert any("description" in r for r in failures(page(GOOD_BODY, METADATA.replace('<meta name="description" content="Open a database connection.">', ""))))
assert any("canonical" in r for r in failures(page(GOOD_BODY, METADATA.replace('<link rel="canonical" href="https://iyi-packs.web.app/github.com/iyilang/db/db">', ""))))
assert any("og:title" in r for r in failures(page(GOOD_BODY, METADATA.replace('<meta property="og:title" content="db v0.5.0">', ""))))
assert any("JSON-LD" in r for r in failures(page(GOOD_BODY, METADATA.replace('{"@context": "https://schema.org", "@type": "APIReference"}', "{not json"))))

# A module with no non-private signatures does not pass by being empty.
empty = json.loads(json.dumps(exports))
empty["modules"][0]["api"]["functions"] = [{"name": "secret_helper", "visibility": "private", "rendered": PRIVATE}]
empty["modules"][0]["api"]["impls"] = []
assert any("no non-private signatures" in r for r in check.problems(empty, page(GOOD_BODY), PACKAGE, MODULE))

print("The docs check passes a complete page and fails when a signature or metadata item is missing.")
