"""Generate ``src/pyecma262/_unicode_tables.py`` from the Unicode Character Database.

    python -I tools/unicode/fetch_ucd.py /tmp/ucd
    python -I tools/unicode/generate.py /tmp/ucd src/pyecma262/_unicode_tables.py

The engine takes no Unicode data from the running Python (``unicodedata``
follows the interpreter's release, and has no scripts, no binary properties and
no simple case folding at all). Every table is baked in here instead, from one
pinned Unicode version, so the library answers the same on every Python.

What is generated:

* the code points of every ``\\p{...}`` value ECMA-262 accepts: General_Category
  values (with the one-letter groups and LC), Script and Script_Extensions
  values, and the 53 binary properties of the specification's table, each
  under exactly the spellings the specification allows;
* the members of the seven properties of strings of the ``v`` flag;
* both Canonicalize functions of ECMA-262 22.2.2.7.3: simple case folding for
  ``u``/``v``, and the legacy full-uppercase rule otherwise, together with their
  equivalence classes, which the compiler uses to close a set under case.

Range lists are stored as base64 of LEB128 varints of (gap, length) pairs and
decoded on first use, so importing the module costs almost nothing.
"""

from __future__ import annotations

import base64
import re
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

UNICODE_VERSION = "18.0.0"
EMOJI_VERSION = "18.0"
MAX_CP = 0x10FFFF

Ranges = list[tuple[int, int]]

# ECMA-262, table "Binary Unicode property aliases": canonical name, then the
# aliases the specification allows. Nothing else is accepted - in particular
# not Unicode's own extra aliases such as WSpace - so this is spelled out
# rather than read from PropertyAliases.txt.
BINARY_PROPERTIES: dict[str, tuple[str, ...]] = {
    "ASCII": (),
    "ASCII_Hex_Digit": ("AHex",),
    "Alphabetic": ("Alpha",),
    "Any": (),
    "Assigned": (),
    "Bidi_Control": ("Bidi_C",),
    "Bidi_Mirrored": ("Bidi_M",),
    "Case_Ignorable": ("CI",),
    "Cased": (),
    "Changes_When_Casefolded": ("CWCF",),
    "Changes_When_Casemapped": ("CWCM",),
    "Changes_When_Lowercased": ("CWL",),
    "Changes_When_NFKC_Casefolded": ("CWKCF",),
    "Changes_When_Titlecased": ("CWT",),
    "Changes_When_Uppercased": ("CWU",),
    "Dash": (),
    "Default_Ignorable_Code_Point": ("DI",),
    "Deprecated": ("Dep",),
    "Diacritic": ("Dia",),
    "Emoji": (),
    "Emoji_Component": ("EComp",),
    "Emoji_Modifier": ("EMod",),
    "Emoji_Modifier_Base": ("EBase",),
    "Emoji_Presentation": ("EPres",),
    "Extended_Pictographic": ("ExtPict",),
    "Extender": ("Ext",),
    "Grapheme_Base": ("Gr_Base",),
    "Grapheme_Extend": ("Gr_Ext",),
    "Hex_Digit": ("Hex",),
    "IDS_Binary_Operator": ("IDSB",),
    "IDS_Trinary_Operator": ("IDST",),
    "ID_Continue": ("IDC",),
    "ID_Start": ("IDS",),
    "Ideographic": ("Ideo",),
    "Join_Control": ("Join_C",),
    "Logical_Order_Exception": ("LOE",),
    "Lowercase": ("Lower",),
    "Math": (),
    "Noncharacter_Code_Point": ("NChar",),
    "Pattern_Syntax": ("Pat_Syn",),
    "Pattern_White_Space": ("Pat_WS",),
    "Quotation_Mark": ("QMark",),
    "Radical": (),
    "Regional_Indicator": ("RI",),
    "Sentence_Terminal": ("STerm",),
    "Soft_Dotted": ("SD",),
    "Terminal_Punctuation": ("Term",),
    "Unified_Ideograph": ("UIdeo",),
    "Uppercase": ("Upper",),
    "Variation_Selector": ("VS",),
    "White_Space": ("space",),
    "XID_Continue": ("XIDC",),
    "XID_Start": ("XIDS",),
}

# Which UCD file each binary property comes from. ASCII, Any and Assigned have
# no file; they are computed.
BINARY_SOURCES: dict[str, str] = {
    **dict.fromkeys(
        [
            "ASCII_Hex_Digit",
            "Bidi_Control",
            "Dash",
            "Deprecated",
            "Diacritic",
            "Extender",
            "Hex_Digit",
            "IDS_Binary_Operator",
            "IDS_Trinary_Operator",
            "Ideographic",
            "Join_Control",
            "Logical_Order_Exception",
            "Noncharacter_Code_Point",
            "Pattern_Syntax",
            "Pattern_White_Space",
            "Quotation_Mark",
            "Radical",
            "Regional_Indicator",
            "Sentence_Terminal",
            "Soft_Dotted",
            "Terminal_Punctuation",
            "Unified_Ideograph",
            "Variation_Selector",
            "White_Space",
        ],
        "ucd/PropList.txt",
    ),
    **dict.fromkeys(
        [
            "Alphabetic",
            "Case_Ignorable",
            "Cased",
            "Changes_When_Casefolded",
            "Changes_When_Casemapped",
            "Changes_When_Lowercased",
            "Changes_When_Titlecased",
            "Changes_When_Uppercased",
            "Default_Ignorable_Code_Point",
            "Grapheme_Base",
            "Grapheme_Extend",
            "ID_Continue",
            "ID_Start",
            "Lowercase",
            "Math",
            "Uppercase",
            "XID_Continue",
            "XID_Start",
        ],
        "ucd/DerivedCoreProperties.txt",
    ),
    "Bidi_Mirrored": "ucd/extracted/DerivedBinaryProperties.txt",
    "Changes_When_NFKC_Casefolded": "ucd/DerivedNormalizationProps.txt",
    **dict.fromkeys(
        [
            "Emoji",
            "Emoji_Component",
            "Emoji_Modifier",
            "Emoji_Modifier_Base",
            "Emoji_Presentation",
            "Extended_Pictographic",
        ],
        "ucd/emoji/emoji-data.txt",
    ),
}

# ECMA-262, table "Binary Unicode properties of strings". No aliases.
STRING_PROPERTY_SOURCES: dict[str, str] = {
    "Basic_Emoji": "emoji/emoji-sequences.txt",
    "Emoji_Keycap_Sequence": "emoji/emoji-sequences.txt",
    "RGI_Emoji_Modifier_Sequence": "emoji/emoji-sequences.txt",
    "RGI_Emoji_Flag_Sequence": "emoji/emoji-sequences.txt",
    "RGI_Emoji_Tag_Sequence": "emoji/emoji-sequences.txt",
    "RGI_Emoji_ZWJ_Sequence": "emoji/emoji-zwj-sequences.txt",
}

GC_GROUPS: dict[str, tuple[str, ...]] = {
    "L": ("Lu", "Ll", "Lt", "Lm", "Lo"),
    "LC": ("Lu", "Ll", "Lt"),
    "M": ("Mn", "Mc", "Me"),
    "N": ("Nd", "Nl", "No"),
    "P": ("Pc", "Pd", "Ps", "Pe", "Pi", "Pf", "Po"),
    "S": ("Sm", "Sc", "Sk", "So"),
    "Z": ("Zs", "Zl", "Zp"),
    "C": ("Cc", "Cf", "Cs", "Co", "Cn"),
}


class UCD:
    def __init__(self, root: Path) -> None:
        self.root = root

    def text(self, rel: str) -> str:
        return (self.root / rel).read_text(encoding="utf-8")

    def check_version(self, rel: str) -> None:
        """Refuse a file that declares a version other than the pinned one."""
        head = self.text(rel)[:2000]
        if rel.startswith("emoji/") or rel.endswith("emoji-data.txt"):
            m = re.search(r"^# Version: (\S+)", head, re.MULTILINE)
            # The UTS #51 files say "18.0"; emoji-data.txt, which lives in the
            # UCD, says "18.0.0".
            want = UNICODE_VERSION if rel.startswith("ucd/") else EMOJI_VERSION
            if m is None or m.group(1) != want:
                raise SystemExit(f"{rel}: expected version {want}, found {m and m.group(1)}")
            return
        first = head.splitlines()[0]
        if not first.startswith("#"):
            return  # UnicodeData.txt carries no header
        if f"-{UNICODE_VERSION}.txt" not in first:
            raise SystemExit(f"{rel}: expected Unicode {UNICODE_VERSION}, header is {first!r}")

    def lines(self, rel: str) -> Iterable[list[str]]:
        """Yields the ';'-separated, stripped fields of each data line."""
        self.check_version(rel)
        for raw in self.text(rel).splitlines():
            line = raw.split("#", 1)[0].strip()
            if line:
                yield [f.strip() for f in line.split(";")]


def parse_range(field: str) -> tuple[int, int]:
    if ".." in field:
        a, b = field.split("..")
        return int(a, 16), int(b, 16)
    v = int(field, 16)
    return v, v


def normalize(ranges: Iterable[tuple[int, int]]) -> Ranges:
    out: Ranges = []
    for s, e in sorted(ranges):
        if s > e:
            raise ValueError(f"inverted range {s:X}..{e:X}")
        if out and s <= out[-1][1] + 1:
            if e > out[-1][1]:
                out[-1] = (out[-1][0], e)
        else:
            out.append((s, e))
    return out


def complement(ranges: Ranges) -> Ranges:
    out: Ranges = []
    nxt = 0
    for s, e in ranges:
        if s > nxt:
            out.append((nxt, s - 1))
        nxt = e + 1
    if nxt <= MAX_CP:
        out.append((nxt, MAX_CP))
    return out


def ranges_of(cps: Iterable[int]) -> Ranges:
    return normalize((c, c) for c in cps)


def read_property_file(ucd: UCD, rel: str) -> dict[str, Ranges]:
    acc: dict[str, list[tuple[int, int]]] = {}
    for f in ucd.lines(rel):
        if len(f) < 2:
            continue
        acc.setdefault(f[1], []).append(parse_range(f[0]))
    return {k: normalize(v) for k, v in acc.items()}


# ------------------------------------------------------------------ encoding


def varint(v: int, out: bytearray) -> None:
    if v < 0:
        raise ValueError(f"varint must be non-negative, got {v}")
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return


def encode_ranges(ranges: Ranges) -> str:
    out = bytearray()
    prev = 0
    for s, e in ranges:
        if s < prev:
            raise ValueError("ranges must be sorted and disjoint")
        varint(s - prev, out)
        varint(e - s, out)
        prev = e + 1
    return base64.b64encode(bytes(out)).decode("ascii")


def encode_ints(values: Sequence[int]) -> str:
    """Encodes a non-decreasing sequence as varint gaps."""
    out = bytearray()
    prev = 0
    for v in values:
        varint(v - prev, out)
        prev = v
    return base64.b64encode(bytes(out)).decode("ascii")


def encode_plain(values: Sequence[int]) -> str:
    """Encodes a sequence of non-negative integers as varints, in order."""
    out = bytearray()
    for v in values:
        varint(v, out)
    return base64.b64encode(bytes(out)).decode("ascii")


def encode_sequences(seqs: Sequence[Sequence[int]]) -> str:
    out = bytearray()
    for seq in seqs:
        varint(len(seq), out)
        for cp in seq:
            varint(cp, out)
    return base64.b64encode(bytes(out)).decode("ascii")


def encode_classes(classes: Sequence[Sequence[int]]) -> str:
    """Encodes equivalence classes as varint(size) then the sorted members."""
    return encode_sequences(classes)


# ------------------------------------------------------------------ tables


def general_categories(ucd: UCD) -> dict[str, Ranges]:
    gc = read_property_file(ucd, "ucd/extracted/DerivedGeneralCategory.txt")
    listed = normalize(r for rs in gc.values() for r in rs)
    unlisted = complement(listed)
    if unlisted:
        # The file lists Cn explicitly; anything it misses is Cn by default.
        gc["Cn"] = normalize(gc.get("Cn", []) + unlisted)
    for group, members in GC_GROUPS.items():
        gc[group] = normalize(r for m in members for r in gc.get(m, []))
    return gc


def value_aliases(ucd: UCD, prop: str) -> list[list[str]]:
    """Each value line of PropertyValueAliases.txt for prop: [short, long, *others]."""
    return [f[1:] for f in ucd.lines("ucd/PropertyValueAliases.txt") if f[0] == prop]


def scripts(ucd: UCD) -> tuple[dict[str, Ranges], dict[str, Ranges], dict[str, str]]:
    sc_lines = value_aliases(ucd, "sc")
    short_to_long = {f[0]: f[1] for f in sc_lines}
    spellings: dict[str, str] = {}
    for f in sc_lines:
        for name in f:
            if name in spellings and spellings[name] != f[1]:
                raise SystemExit(f"script spelling {name} is ambiguous")
            spellings[name] = f[1]

    sc_ranges = read_property_file(ucd, "ucd/Scripts.txt")
    for name in sc_ranges:
        if name not in short_to_long.values():
            raise SystemExit(f"Scripts.txt names a script PropertyValueAliases.txt lacks: {name}")

    # Script of every code point; unlisted ones are Unknown.
    script_of = ["Unknown"] * (MAX_CP + 1)
    for name, rs in sc_ranges.items():
        for s, e in rs:
            for cp in range(s, e + 1):
                script_of[cp] = name

    # Script_Extensions: listed code points take their list, the rest their
    # Script value.
    scx_of: dict[int, tuple[str, ...]] = {}
    for f in ucd.lines("ucd/ScriptExtensions.txt"):
        s, e = parse_range(f[0])
        names = tuple(short_to_long[c] for c in f[1].split())
        for cp in range(s, e + 1):
            if cp in scx_of:
                raise SystemExit(f"ScriptExtensions.txt lists U+{cp:04X} twice")
            scx_of[cp] = names

    sc_cps: dict[str, list[int]] = {long: [] for long in short_to_long.values()}
    scx_cps: dict[str, list[int]] = {long: [] for long in short_to_long.values()}
    for cp in range(MAX_CP + 1):
        sc_cps[script_of[cp]].append(cp)
        for name in scx_of.get(cp, (script_of[cp],)):
            scx_cps[name].append(cp)
    sc = {k: ranges_of(v) for k, v in sc_cps.items()}
    scx = {k: ranges_of(v) for k, v in scx_cps.items()}
    return sc, scx, spellings


def binary_properties(ucd: UCD, gc: dict[str, Ranges]) -> dict[str, Ranges]:
    files: dict[str, dict[str, Ranges]] = {}
    out: dict[str, Ranges] = {}
    for name in BINARY_PROPERTIES:
        if name == "ASCII":
            out[name] = [(0, 0x7F)]
        elif name == "Any":
            out[name] = [(0, MAX_CP)]
        elif name == "Assigned":
            out[name] = complement(gc["Cn"])
        else:
            rel = BINARY_SOURCES[name]
            if rel not in files:
                files[rel] = read_property_file(ucd, rel)
            if name not in files[rel]:
                # A silently empty property would match nothing at run time.
                raise SystemExit(f"{name} not found in {rel}")
            out[name] = files[rel][name]
    return out


def string_properties(ucd: UCD) -> dict[str, list[tuple[int, ...]]]:
    out: dict[str, list[tuple[int, ...]]] = {name: [] for name in STRING_PROPERTY_SOURCES}
    for rel in sorted(set(STRING_PROPERTY_SOURCES.values())):
        for f in ucd.lines(rel):
            prop = f[1]
            if prop not in out or STRING_PROPERTY_SOURCES[prop] != rel:
                continue
            if ".." in f[0]:
                s, e = parse_range(f[0])
                out[prop].extend((cp,) for cp in range(s, e + 1))
            else:
                out[prop].append(tuple(int(h, 16) for h in f[0].split()))
    for name, seqs in out.items():
        if not seqs:
            raise SystemExit(f"property of strings {name} has no members")
        if len(set(seqs)) != len(seqs):
            raise SystemExit(f"property of strings {name} lists a member twice")
    rgi: set[tuple[int, ...]] = set()
    for seqs in out.values():
        rgi.update(seqs)
    out["RGI_Emoji"] = sorted(rgi)
    return {k: sorted(v) for k, v in out.items()}


def simple_case_folding(ucd: UCD) -> dict[int, int]:
    """CaseFolding.txt, statuses C and S: the Canonicalize of u and v."""
    fold: dict[int, int] = {}
    for f in ucd.lines("ucd/CaseFolding.txt"):
        if f[1] in ("C", "S"):
            cp = int(f[0], 16)
            to = int(f[2], 16)
            if cp in fold:
                raise SystemExit(f"CaseFolding.txt folds U+{cp:04X} twice")
            fold[cp] = to
    for to in fold.values():
        if fold.get(to, to) != to:
            raise SystemExit(f"fold target U+{to:04X} is not a fixpoint")
    return fold


def legacy_canonicalize(ucd: UCD) -> dict[int, int]:
    """The Canonicalize of patterns without u or v, for every code unit.

    ECMA-262 22.2.2.7.3: ``toUppercase`` by the Unicode Default Case
    Conversion algorithm - the full mapping, so SpecialCasing.txt's
    unconditional entries take precedence over UnicodeData.txt's simple one -
    and the character is returned unchanged when the result is not exactly
    one code unit, or when it would map a non-ASCII character to ASCII.
    """
    simple_upper: dict[int, int] = {}
    for f in ucd.lines("ucd/UnicodeData.txt"):
        if f[12]:
            simple_upper[int(f[0], 16)] = int(f[12], 16)
    full_upper: dict[int, tuple[int, ...]] = {}
    for f in ucd.lines("ucd/SpecialCasing.txt"):
        condition = f[4] if len(f) > 4 else ""
        if condition:
            continue  # language- or context-sensitive; not part of toUppercase
        full_upper[int(f[0], 16)] = tuple(int(h, 16) for h in f[3].split())

    canon: dict[int, int] = {}
    for ch in range(0x10000):
        if 0xD800 <= ch <= 0xDFFF:
            continue
        upper = full_upper.get(ch, (simple_upper.get(ch, ch),))
        utf16_len = sum(2 if cp > 0xFFFF else 1 for cp in upper)
        if utf16_len != 1:
            continue
        cu = upper[0]
        if ch >= 128 and cu < 128:
            continue
        if cu != ch:
            canon[ch] = cu
    return canon


def equivalence_classes(canon: dict[int, int], universe: int) -> list[list[int]]:
    """Code points grouped by Canonicalize value; only classes of two or more."""
    groups: dict[int, list[int]] = {}
    for cp in range(universe + 1):
        groups.setdefault(canon.get(cp, cp), []).append(cp)
    return sorted(sorted(g) for g in groups.values() if len(g) > 1)


# ------------------------------------------------------------------ output


def emit_dict(name: str, annotation: str, entries: dict[str, str]) -> str:
    lines = [f"{name}: {annotation} = {{"]
    for k in sorted(entries):
        lines.append(f"    {k!r}: {entries[k]!r},")
    lines.append("}")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    ucd = UCD(Path(argv[1]))
    out_path = Path(argv[2])

    gc = general_categories(ucd)
    gc_spellings: dict[str, str] = {}
    for f in value_aliases(ucd, "gc"):
        if f[0] not in gc:
            raise SystemExit(f"General_Category value {f[0]} has no table")
        for name in f:
            gc_spellings[name] = f[0]
    for key in gc:
        if key not in gc_spellings:
            raise SystemExit(f"General_Category table {key} has no spelling")

    sc, scx, sc_spellings = scripts(ucd)
    binary = binary_properties(ucd, gc)
    binary_spellings = {n: n for n in BINARY_PROPERTIES}
    for n, aliases in BINARY_PROPERTIES.items():
        for a in aliases:
            binary_spellings[a] = n

    strings = string_properties(ucd)
    scf = simple_case_folding(ucd)
    legacy = legacy_canonicalize(ucd)
    fold_classes = equivalence_classes(scf, MAX_CP)
    legacy_classes = equivalence_classes(legacy, 0xFFFF)

    def pairs(m: dict[int, int]) -> tuple[str, str]:
        keys = sorted(m)
        return encode_ints(keys), encode_plain([m[k] for k in keys])

    scf_keys, scf_vals = pairs(scf)
    legacy_keys, legacy_vals = pairs(legacy)

    parts = [
        (
            '"""Unicode data tables. GENERATED FILE - DO NOT EDIT.\n\n'
            f"Generated by tools/unicode/generate.py from the Unicode Character Database\n"
            f"{UNICODE_VERSION} (emoji data {EMOJI_VERSION}). See that script for the encoding.\n"
            '"""\n'
        ),
        "# ruff: noqa: E501\n",
        f"UNICODE_VERSION = {UNICODE_VERSION!r}\n",
        emit_dict(
            "GENERAL_CATEGORY_SPELLINGS",
            "dict[str, str]",
            gc_spellings,
        ),
        emit_dict(
            "GENERAL_CATEGORY",
            "dict[str, str]",
            {k: encode_ranges(v) for k, v in gc.items()},
        ),
        emit_dict("SCRIPT_SPELLINGS", "dict[str, str]", sc_spellings),
        emit_dict("SCRIPT", "dict[str, str]", {k: encode_ranges(v) for k, v in sc.items()}),
        emit_dict(
            "SCRIPT_EXTENSIONS",
            "dict[str, str]",
            {k: encode_ranges(v) for k, v in scx.items()},
        ),
        emit_dict("BINARY_SPELLINGS", "dict[str, str]", binary_spellings),
        emit_dict(
            "BINARY",
            "dict[str, str]",
            {k: encode_ranges(v) for k, v in binary.items()},
        ),
        emit_dict(
            "STRING_PROPERTIES",
            "dict[str, str]",
            {k: encode_sequences(v) for k, v in strings.items()},
        ),
        f"SIMPLE_FOLD_KEYS = {scf_keys!r}\n",
        f"SIMPLE_FOLD_VALUES = {scf_vals!r}\n",
        f"LEGACY_CANON_KEYS = {legacy_keys!r}\n",
        f"LEGACY_CANON_VALUES = {legacy_vals!r}\n",
        f"FOLD_CLASSES = {encode_classes(fold_classes)!r}\n",
        f"LEGACY_CLASSES = {encode_classes(legacy_classes)!r}\n",
    ]
    out_path.write_text("\n".join(parts), encoding="utf-8")
    print(f"wrote {out_path} ({out_path.stat().st_size / 1024:.1f} KiB)")
    print(f"  general categories {len(gc)}, scripts {len(sc)}, binary {len(binary)}")
    print(f"  simple folds {len(scf)}, legacy canonicalize {len(legacy)}")
    print(f"  fold classes {len(fold_classes)}, legacy classes {len(legacy_classes)}")
    for k, v in strings.items():
        print(f"  strings {k:30} {len(v)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
