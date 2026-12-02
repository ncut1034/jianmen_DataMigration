"""Convert simple PDF parser tables with the Python standard library."""

from html.parser import HTMLParser
import re


TABLE_START = re.compile(r"<table\b", re.IGNORECASE)
BLOCK = re.compile(
    r"<!--.*?(?:-->|\Z)|(?<!`)(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`)"
    r"|<html\b[^>]*>.*?(?:</html\s*>|\Z)"
    r"|(?P<table><table\b[^>]*>)", re.IGNORECASE | re.DOTALL
)
TABLE_BOUNDARY = re.compile(r"<!--.*?(?:-->|\Z)|<(?P<close>/)?table\b[^>]*>", re.IGNORECASE | re.DOTALL)
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)")
PARENTS = {
    "html": {None}, "body": {"html"}, "table": {None, "body"},
    "thead": {"table"}, "tbody": {"table"}, "tfoot": {"table"},
    "tr": {"table", "thead", "tbody", "tfoot"}, "td": {"tr"}, "th": {"tr"},
}
INLINE = {"b", "strong", "i", "em", "span", "p", "div", "a"}
VOID = {"br", "img"}
PRESENTATION = {"align", "valign", "class", "style", "border", "width", "height",
                "cellpadding", "cellspacing"}
SAFE_DESTINATION = re.compile(r"(?:https?://[^<>\s\\]+|/(?!/)[^<>\s\\]+)", re.IGNORECASE)


class UnsupportedTable(ValueError):
    pass


class TableParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.tables = []
        self.cell = None

    def handle_starttag(self, tag, attrs):
        parent = self.stack[-1][0] if self.stack else None
        attributes = dict(attrs)
        allowed = PRESENTATION | {"lang", "dir"}
        if tag in ("td", "th"):
            for name in ("rowspan", "colspan"):
                if name in attributes and attributes.pop(name) != "1":
                    raise UnsupportedTable("merged_cells")
        if tag == "a":
            allowed |= {"href", "title"}
        if tag == "img":
            allowed |= {"src", "alt", "title"}
        if attributes.keys() - allowed:
            raise UnsupportedTable("unsupported_attributes")

        if tag in PARENTS:
            if parent not in PARENTS[tag]:
                raise UnsupportedTable("unsupported_structure")
        elif tag not in INLINE | VOID or self.cell is None:
            raise UnsupportedTable("unsupported_markup")

        offset = len(self.cell) if self.cell is not None else 0
        if tag == "table":
            self.tables.append([])
        elif tag == "tr":
            self.tables[-1].append([])
        elif tag in ("td", "th"):
            self.cell = []
        elif tag in ("br", "p", "div"):
            self.cell.append(" ")
        elif tag == "img":
            self.cell.append(markdown_link(attributes.get("alt") or "", attributes.get("src"), image=True))
        if tag not in VOID:
            self.stack.append((tag, offset, attributes.get("href")))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1][0] != tag:
            raise UnsupportedTable("unbalanced_html")
        _, offset, href = self.stack.pop()
        if tag in ("td", "th"):
            value = re.sub(r" +", " ", "".join(self.cell)).strip(" ")
            self.tables[-1][-1].append((value, tag == "th"))
            self.cell = None
        elif tag == "a":
            self.cell[offset:] = [markdown_link("".join(self.cell[offset:]), href)]
        elif tag in ("p", "div"):
            self.cell.append(" ")

    def handle_data(self, data):
        if self.cell is not None:
            text = re.sub(r"[ \t\r\n\f]+", " ", data)
            self.cell.append(re.sub(r"(\\*)([<>|])", lambda match: "\\" * (2 * len(match[1]) + 1) + match[2], text))
        elif data.strip():
            raise UnsupportedTable("text_outside_cells")

    def handle_decl(self, declaration):
        raise UnsupportedTable("unsupported_markup")

    def handle_pi(self, data):
        raise UnsupportedTable("unsupported_markup")

    def unknown_decl(self, data):
        raise UnsupportedTable("unsupported_markup")


def markdown_link(label, destination, *, image=False):
    if not destination or not SAFE_DESTINATION.fullmatch(destination):
        raise UnsupportedTable("unsupported_link")
    label = re.sub(r"([\[\]])", r"\\\1", label)
    return ("!" if image else "") + f"[{label}](<{destination.replace('|', '%7C')}>)"


def table_markdown(block):
    parser = TableParser()
    try:
        parser.feed(block)
        parser.close()
    except (AssertionError, RecursionError):
        raise UnsupportedTable("unbalanced_html") from None
    if parser.stack or len(parser.tables) != 1:
        raise UnsupportedTable("unbalanced_html")
    rows = parser.tables[0]
    if not rows or not rows[0] or any(len(row) != len(rows[0]) for row in rows):
        raise UnsupportedTable("uneven_rows")
    values = [[cell for cell, _ in row] for row in rows]
    if not all(header for _, header in rows[0]):
        values.insert(0, [""] * len(rows[0]))
    values.insert(1, ["---"] * len(rows[0]))
    return "\n".join("| " + " | ".join(row) + " |" for row in values)


def table_end(text, start, limit):
    depth = 1
    for tag in TABLE_BOUNDARY.finditer(text, start, limit):
        if tag[0].startswith("<!--"):
            continue
        depth += -1 if tag["close"] else 1
        if depth == 0:
            return tag.end()
    return limit


def convert_html_tables(text):
    """Return text, converted count and reasons for any skipped HTML blocks."""
    replacements = []
    skipped = []
    fence = None
    segment_start = 0
    offset = 0

    def scan(start, end):
        cursor = start
        while cursor < end:
            match = BLOCK.search(text, cursor, end)
            if match is None:
                break
            cursor = table_end(text, match.end(), end) if match["table"] else match.end()
            block = text[match.start():cursor]
            if not block.startswith("<") or block.startswith("<!--") or not TABLE_START.search(block):
                continue
            left = text[text.rfind("\n", 0, match.start()) + 1:match.start()]
            line_end = text.find("\n", cursor)
            right = text[cursor:len(text) if line_end < 0 else line_end]
            if not re.fullmatch(r" {0,3}", left) or right.strip():
                skipped.append("not_standalone")
                continue
            try:
                converted = table_markdown(block)
            except UnsupportedTable as exc:
                skipped.append(str(exc))
                continue
            begin = match.start() - len(left)
            prefix = "\n" if begin and not re.search(r"\n[ \t\r]*\n\Z", text[max(0, begin - 128):begin]) else ""
            suffix = "\n" if right or (line_end >= 0 and not re.match(r"\n[ \t\r]*\n", text[line_end:])) else ""
            replacements.append((begin, cursor, prefix + converted + suffix))

    for line in text.splitlines(keepends=True):
        marker = FENCE.match(line)
        if marker and fence is None and (marker[1][0] == "~" or "`" not in marker[2]):
            scan(segment_start, offset)
            fence = marker[1]
        elif (marker and fence and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
              and not marker[2].strip()):
            fence = None
            segment_start = offset + len(line)
        offset += len(line)
    if fence is None:
        scan(segment_start, len(text))
    parts = []
    offset = 0
    for start, end, value in replacements:
        parts.extend((text[offset:start], value))
        offset = end
    parts.append(text[offset:])
    return "".join(parts), len(replacements), skipped
