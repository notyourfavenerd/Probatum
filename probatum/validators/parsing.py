"""Deterministic reading of source text and reports. One parser, shared by every check."""
import re

MAX_CONTEXT_SIDE, MAX_HEADING_WORDS = 200, 8

CITE = re.compile(r"\[(F\d+)\]")


ABBREVIATION = re.compile(r"(?:\b(?:vs|e\.g|i\.e|cf|approx|incl|excl|Mr|Mrs|Dr|St|Inc|Ltd|Co)|\b(?-i:[A-Z]))\.$", re.I)


def norm(s: str) -> str:
    s = s.translate(str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u00a0": " "}))
    return re.sub(r"\s+", " ", s).strip()


def _split(line: str) -> list[str]:
    # "Claim. [F1]" means the same as "Claim [F1]." so move trailing citations inside the sentence first
    line = re.sub(r"([.!?][\"'\u201d\u2019)*_]*)((?:\s*\[F\d+\])+)", r"\2\1", line)
    out: list[str] = []
    for part in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\[])", line):
        if out and ABBREVIATION.search(out[-1]):
            out[-1] += " " + part
        else:
            out.append(part)
    return out


def sentences(md: str) -> list[dict]:
    """The one reading of a report, shared by the citation gate and the support check.

    `exempt` marks text that needs no citation: short headings, table header rows and the 'Not covered'
    section. Anything exempt that carries a citation is still support-checked.
    """
    lines = [x.strip() for x in md.splitlines()]
    out, not_covered = [], False
    for i, line in enumerate(lines):
        if not re.search(r"[^\W_]", line):
            continue  # blank lines, rules, table separators
        heading = line.startswith("#")
        body = re.sub(r"^(?:#+|>|[-*+\u2022](?=\s)|\d+[.)](?=\s))\s*", "", line).strip()
        title = body.strip("*_: ").lower() == "not covered"
        if title or heading:
            not_covered = title
        if title:
            continue
        table = line.startswith("|")
        header = table and i + 1 < len(lines) and re.fullmatch(r"\|[\s:|-]*-[\s:|-]*", lines[i + 1]) is not None
        for sent in [body] if table else _split(body):
            text = re.sub(r"\s*\[F\d+\]", "", sent).strip()
            short_title = heading and len(text.split()) <= MAX_HEADING_WORDS and not text.endswith((".", "!", "?"))
            out.append({"raw": sent, "text": text, "cites": sorted(set(CITE.findall(sent))),
                        "exempt": not_covered or bool(header) or short_title})
    return out


def find_quote(quote: str, text: str) -> str | None:
    """The text around the first whole occurrence of `quote`, or None.

    Both arguments are already normalised. A match that starts or ends inside a word or number does not
    count, so "$8" is not found in "$80" or "$8.50".
    """
    i = text.find(quote)
    while i >= 0:
        j = i + len(quote)
        before, after = text[:i], text[j:]
        cut_start = quote[0].isalnum() and (before[-1:].isalnum() or (quote[0].isdigit() and re.search(r"\d[.,]$", before)))
        cut_end = quote[-1].isalnum() and (after[:1].isalnum() or (quote[-1].isdigit() and re.match(r"[.,]\d", after)))
        if not cut_start and not cut_end:
            left = re.split(r"(?<=[.!?])\s+", before[-MAX_CONTEXT_SIDE:])[-1]
            right = "" if quote.endswith((".", "!", "?")) else re.split(r"(?<=[.!?])\s+", after[:MAX_CONTEXT_SIDE])[0]
            return (left + quote + right).strip()
        i = text.find(quote, i + 1)
    return None
