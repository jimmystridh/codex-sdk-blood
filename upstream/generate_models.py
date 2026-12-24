"""Generate models.blood from the Codex Python SDK's own generated protocol models.

    uv run --no-project upstream/generate_models.py --source PATH_TO_CODEX_CHECKOUT [--check]

The Python SDK publishes about 1,200 models. This takes the ones that its public API names, the
events that a turn's stream can carry, and everything those refer to. See UPSTREAM.md for where the
line is and why. With --check nothing is written, and the exit status says whether models.blood is
up to date.
"""

import argparse
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SDK = "sdk/python/src/openai_codex"

# `codex.Thread` is the handle that runs turns, so the stored record gets another name.
RENAMED = {"Thread": "ThreadRecord"}
# Carried by the wire but not by a turn's stream.
EXTRA_NOTIFICATIONS = ["account/login/completed"]
# Raw items have no entry in the notification schema. The Python SDK keeps their type by hand.
EXTRA_MODELS = ["LoginAccountResponse"]
KEYWORDS = {"type": "tag", "namespace": "tool_namespace"}
SCALARS = {"str": "str", "int": "i64", "float": "f64", "bool": "bool", "Any": "std.json.Value"}
RAW = "std.json.Value"
# Unions whose members count only if moderation.blood finds nothing unknown in them.
READ_STRICTLY = {"AgentMessageDisplay"}
# Records that Python corrects while it reads them, and what moderation.blood does to the same end.
CORRECTED = {"AgentMessageModeration": "fail_safe"}


class Models:
    def __init__(self, source: Path) -> None:
        self.source = source / SDK
        tree = ast.parse((self.source / "generated/v2_all.py").read_text())
        self.classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
        self.emitted: dict[str, str] = {}
        self.pending: list[str] = []

    def notifications(self) -> tuple[dict[str, str], set[str]]:
        tree = ast.parse((self.source / "generated/notification_registry.py").read_text())
        methods: dict[str, str] = {}
        of_turns: set[str] = set()
        for node in tree.body:
            if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
                continue
            if node.target.id == "NOTIFICATION_MODELS":
                for key, value in zip(node.value.keys, node.value.values):
                    methods[key.value] = value.id
            elif node.target.id in ("DIRECT_TURN_ID_NOTIFICATION_TYPES", "NESTED_TURN_NOTIFICATION_TYPES"):
                of_turns |= {item.id for item in node.value.elts}
        typed = {m: name for m, name in methods.items() if name in of_turns or m in EXTRA_NOTIFICATIONS}
        return typed, of_turns

    def curated(self) -> list[str]:
        tree = ast.parse((self.source / "types.py").read_text())
        names = [a.name for node in tree.body if isinstance(node, ast.ImportFrom) for a in node.names]
        return [name for name in names if name in self.classes]

    # -- what a class is ---------------------------------------------------------------------

    def base(self, node: ast.ClassDef) -> tuple[str, ast.expr | None]:
        base = node.bases[0]
        if isinstance(base, ast.Subscript) and base.value.id == "RootModel":
            return "root", base.slice
        return ("enum" if any(b.id == "Enum" for b in node.bases) else "model"), None

    def enum_values(self, node: ast.ClassDef) -> list[str]:
        return [item.value.value for item in node.body if isinstance(item, ast.Assign)]

    def fields(self, node: ast.ClassDef) -> list[tuple[str, str, ast.expr, ast.expr | None]]:
        found = []
        for item in node.body:
            if not isinstance(item, ast.AnnAssign):
                continue
            kind, alias = item.annotation, item.target.id
            if isinstance(kind, ast.Subscript) and getattr(kind.value, "id", "") == "Annotated":
                kind, meta = kind.slice.elts[0], kind.slice.elts[1]
                for keyword in meta.keywords:
                    if keyword.arg == "alias":
                        alias = keyword.value.value
            found.append((item.target.id, alias, kind, item.value))
        return found

    def tag_of(self, name: str) -> tuple[str, str] | None:
        """The field that tells a union member apart, and its value."""
        node = self.classes.get(name)
        if node is None or self.base(node)[0] != "model":
            return None
        for _, alias, kind, _ in self.fields(node):
            value = literal(kind)
            if value is not None and alias in ("type", "mode", "kind"):
                return alias, value
        return None

    # -- types -------------------------------------------------------------------------------

    def type_of(self, kind: ast.expr) -> tuple[str, bool]:
        """The Blood type of an annotation, and whether it may be null."""
        parts = members(kind)
        nullable = any(is_none(p) for p in parts)
        parts = [p for p in parts if not is_none(p)]
        if len(parts) != 1:
            return RAW, nullable
        return self.single(parts[0]), nullable

    def single(self, kind: ast.expr) -> str:
        if isinstance(kind, ast.Name):
            return SCALARS.get(kind.id) or self.named(kind.id)
        if literal(kind) is not None:
            return "str"
        if is_number_literal(kind):
            return "i64"
        if isinstance(kind, ast.Subscript) and isinstance(kind.value, ast.Name):
            if kind.value.id == "Annotated":
                return self.single(kind.slice.elts[0])
            if kind.value.id == "list":
                inner, nullable = self.type_of(kind.slice)
                return f"Vec<Option<{inner}>>" if nullable else f"Vec<{inner}>"
            if kind.value.id == "dict":
                inner, nullable = self.type_of(kind.slice.elts[1])
                return RAW if inner == RAW or nullable else f"Map<str, {inner}>"
        return RAW

    def named(self, name: str) -> str:
        node = self.classes.get(name)
        if node is None:
            return RAW
        form, root = self.base(node)
        if form == "root" and self.union_of(name) is None:
            root = root if not is_annotated(root) else root.slice.elts[0]
            kind, nullable = self.type_of(root)
            return RAW if nullable else kind
        self.want(name)
        return RENAMED.get(name, name)

    def want(self, name: str) -> None:
        if name not in self.emitted and name not in self.pending:
            self.pending.append(name)

    def union_of(self, name: str):
        """A root model that becomes an enum: its plain strings, and its tagged members."""
        parts = [p for p in members(self.base(self.classes[name])[1]) if not is_none(p)]
        words: list[str] = []
        tagged: list[tuple[str, str]] = []
        fields: set[str] = set()
        other = False
        for part in parts:
            target = part.id if isinstance(part, ast.Name) else None
            if literal(part) is not None:
                words.append(literal(part))
            elif target in self.classes and self.base(self.classes[target])[0] == "enum":
                words += self.enum_values(self.classes[target])
            elif target is not None and self.tag_of(target) is not None:
                field, value = self.tag_of(target)
                fields.add(field)
                tagged.append((value, target))
            else:
                other = True
        if words and not tagged:
            return words, [], "", other
        if tagged and not words and not other and len(fields) == 1:
            return [], tagged, fields.pop(), False
        return None

    # -- output ------------------------------------------------------------------------------

    def emit_all(self, roots: list[str]) -> str:
        for root in roots:
            self.want(root)
        while self.pending:
            name = self.pending.pop()
            self.emitted[name] = ""
            self.emitted[name] = self.emit(name)
        return "\n".join(self.emitted[name] for name in sorted(self.emitted, key=lambda n: RENAMED.get(n, n)) if self.emitted[name])

    def emit(self, name: str) -> str:
        node = self.classes[name]
        form, _ = self.base(node)
        if form == "enum":
            return words_enum(RENAMED.get(name, name), self.enum_values(node), False)
        if form == "root":
            union = self.union_of(name)
            if union is None:
                return ""
            words, tagged, field, structured = union
            if words:
                return words_enum(name, words, structured)
            return self.tagged_enum(name, tagged, field)
        return self.struct(name, node)

    def struct(self, name: str, node: ast.ClassDef) -> str:
        shown = RENAMED.get(name, name)
        lines = []
        for field, alias, kind, default in self.fields(node):
            blood_name = KEYWORDS.get(field, field)
            blood_type, nullable = self.type_of(kind)
            value = literal(kind)
            attribute = "" if camel(blood_name) == alias else f'@std.Json(rename: "{alias}") '
            initial = ""
            if value is not None and not nullable:
                initial = f' = "{value}"'
            elif nullable:
                inner, blood_type = blood_type, f"Option<{blood_type}>"
                initial = f" = {default_of(default, inner)}"
            elif default is not None:
                initial = f" = {plain_default(default, blood_type)}"
            lines.append(f"    {attribute}pub {blood_name}: {blood_type}{initial},")
        body = "\n".join(lines)
        if name in CORRECTED:
            return corrected_struct(name, body, CORRECTED[name])
        return f'@derive(std.Json, Eq)\n@std.Json(rename_all: "camelCase")\npub struct {shown} {{\n{body}\n}}\n' if lines else f"@derive(std.Json, Eq)\npub struct {shown} {{}}\n"

    def tagged_enum(self, name: str, tagged: list[tuple[str, str]], field: str) -> str:
        for _, target in tagged:
            self.want(target)
        values = [value for value, _ in tagged]
        cases = [
            # Two shapes can share a tag. Then the name of the shape tells them apart.
            (pascal(value) + (target.removesuffix(name) if values.count(value) > 1 else ""), value, RENAMED.get(target, target))
            for value, target in tagged
        ]
        variants = "\n".join(f"    {case} {{ value: {target} }}," for case, _, target in cases)
        writes = "\n".join(f"            .{case} {{ value }} => std.Json.to_json(value, mut out, mut at)," for case, _, _ in cases)
        reads = "\n".join(
            f'    if tag == "{value}" && (try std.json.decode_bytes<{target}>(text)) is .Ok(value){f" && is_understood(.{case} {{ value: value.clone() }})" if name in READ_STRICTLY else ""} {{ return .{case} {{ value: value.clone() }} }}'
            for case, value, target in cases
        )
        return f"""@derive(Eq)
pub enum {name} {{
{variants}
    /// A kind that this version doesn't know, or a known kind in another shape.
    Unrecognized {{ value: std.json.Value }},
}}

impl std.Json for {name} {{
    fn to_json(x: Self, mut out: [u8], mut at: u64) {{
        match x {{
{writes}
            .Unrecognized {{ value }} => std.Json.to_json(value, mut out, mut at),
        }}
    }}
    fn from_json(bytes: [u8], mut at: u64) -> Self fails {{ std.json.Bad }} {{ read_{snake(name)}(bytes, mut at, 0)? }}
    fn from_json_at(bytes: [u8], mut at: u64, depth: u64) -> Self fails {{ std.json.Bad }} {{ read_{snake(name)}(bytes, mut at, depth)? }}
    fn absent() -> Self fails {{ std.json.Bad }} {{ fail missing_model("{name}") }}
}}

priv fn read_{snake(name)}(bytes: [u8], mut at: u64, depth: u64) -> {name} fails {{ std.json.Bad }} {{
    let from = std.json.skip_ws(bytes, at)
    let raw: std.json.Value = std.Json.from_json_at(bytes, mut at, depth)?
    let text = bytes[from..at]
    let tag = text_at(raw, "{field}") ?? ""
{reads}
    .Unrecognized {{ value: raw }}
}}
"""


def words_enum(name: str, words: list[str], structured: bool) -> str:
    cases = [(pascal(word), word) for word in words]
    if len({case for case, _ in cases}) != len(cases):
        raise SystemExit(f"{name}: two values give the same variant name")
    variants = "\n".join(f"    {case}," for case, _ in cases)
    writes = "\n".join(f'        .{case} => "{word}",' for case, word in cases)
    reads = "\n".join(f'    if value == "{word}" {{ return .{case} }}' for case, word in cases)
    extra_variant = "    /// A value that is an object instead of a name.\n    Structured { value: std.json.Value },\n" if structured else ""
    extra_write = '        .Structured { value } => value.encode(),\n' if structured else ""
    to_json = (
        "        if x is .Structured { value } { std.Json.to_json(value, mut out, mut at) } else { std.json.put_str(mut out, mut at, x.name()) }"
        if structured
        else "        std.json.put_str(mut out, mut at, x.name())"
    )
    read_object = (
        """    let raw: std.json.Value = std.Json.from_json_at(bytes, mut at, depth)?
    if raw.as_str() is .Some(name) { from_name_of_NAME(name) } else { .Structured { value: raw } }"""
        if structured
        else "    from_name_of_NAME(std.json.get_str(bytes, mut at)?)"
    ).replace("NAME", snake(name))
    depth = "depth" if structured else "_depth"
    read = f"read_{snake(name)}"
    zero, pass_on, takes = (", 0", ", depth", ", depth: u64") if structured else ("", "", "")
    return f"""@derive(Eq)
pub enum {name} {{
{variants}
    /// A name that this version doesn't know.
    Unrecognized {{ name: str }},
{extra_variant}}}

/// How the protocol spells it.
pub fn {name}.name(x: {name}) -> str {{
    match x {{
{writes}
{extra_write}        .Unrecognized {{ name }} => name.clone(),
    }}
}}

priv fn from_name_of_{snake(name)}(value: str) -> {name} {{
{reads}
    .Unrecognized {{ name: value.clone() }}
}}

impl Show for {name} {{
    fn show(x: Self, mut out: str) {{ out.push(x.name()) }}
}}

impl std.Json for {name} {{
    fn to_json(x: Self, mut out: [u8], mut at: u64) {{
{to_json}
    }}
    fn from_json(bytes: [u8], mut at: u64) -> Self fails {{ std.json.Bad }} {{ {read}(bytes, mut at{zero})? }}
    fn from_json_at(bytes: [u8], mut at: u64, {depth}: u64) -> Self fails {{ std.json.Bad }} {{ {read}(bytes, mut at{pass_on})? }}
    fn absent() -> Self fails {{ std.json.Bad }} {{ fail missing_model("{name}") }}
}}

priv fn {read}(bytes: [u8], mut at: u64{takes}) -> {name} fails {{ std.json.Bad }} {{
{read_object}
}}
"""


def members(kind: ast.expr) -> list[ast.expr]:
    if isinstance(kind, ast.BinOp) and isinstance(kind.op, ast.BitOr):
        return members(kind.left) + members(kind.right)
    if is_annotated(kind):
        return members(kind.slice.elts[0])
    return [kind]


def is_annotated(kind) -> bool:
    return isinstance(kind, ast.Subscript) and getattr(kind.value, "id", "") == "Annotated"


def is_none(kind: ast.expr) -> bool:
    return isinstance(kind, ast.Constant) and kind.value is None


def literal(kind: ast.expr) -> str | None:
    if is_annotated(kind):
        return literal(kind.slice.elts[0])
    if isinstance(kind, ast.Subscript) and getattr(kind.value, "id", "") == "Literal" and isinstance(kind.slice, ast.Constant):
        return kind.slice.value if isinstance(kind.slice.value, str) else None
    return None


def is_number_literal(kind: ast.expr) -> bool:
    return (
        isinstance(kind, ast.Subscript)
        and getattr(kind.value, "id", "") == "Literal"
        and isinstance(kind.slice, ast.Constant)
        and type(kind.slice.value) is int
    )


def corrected_struct(name: str, body: str, correct: str) -> str:
    """A record that is read as it was sent and then handed to a function of the package."""
    fields = re.findall(r"pub (\w+): ([^=,]+)", body)
    moved = ", ".join(f"{field}: x.{field}" + ("" if kind.strip() in ("bool", "i64", "f64") else ".clone()") for field, kind in fields)
    return f"""@derive(Eq)
pub struct {name} {{
{body}
}}

@derive(std.Json, Eq)
@std.Json(rename_all: "camelCase")
priv struct {name}AsSent {{
{body}
}}

impl std.Json for {name} {{
    fn to_json(x: Self, mut out: [u8], mut at: u64) {{ std.Json.to_json({name}AsSent {{ {moved} }}, mut out, mut at) }}
    fn from_json(bytes: [u8], mut at: u64) -> Self fails {{ std.json.Bad }} {{ read_{snake(name)}(bytes, mut at, 0)? }}
    fn from_json_at(bytes: [u8], mut at: u64, depth: u64) -> Self fails {{ std.json.Bad }} {{ read_{snake(name)}(bytes, mut at, depth)? }}
    fn absent() -> Self fails {{ std.json.Bad }} {{ fail missing_model("{name}") }}
}}

priv fn read_{snake(name)}(bytes: [u8], mut at: u64, depth: u64) -> {name} fails {{ std.json.Bad }} {{
    let x: {name}AsSent = std.Json.from_json_at(bytes, mut at, depth)?
    {correct}({name} {{ {moved} }})
}}
"""


def default_of(value: ast.expr | None, blood_type: str) -> str:
    if value is None or is_none(value):
        return ".None"
    plain = plain_default(value, blood_type)
    return ".None" if plain is None else f".Some({plain})"


def plain_default(value: ast.expr, blood_type: str):
    if isinstance(value, ast.List) and not value.elts:
        return "[]"
    if isinstance(value, ast.Constant):
        if isinstance(value.value, bool):
            return str(value.value).lower()
        if isinstance(value.value, str):
            return f'"{value.value}"' if blood_type == "str" else f".{pascal(value.value)}"
        return str(value.value)
    return None


def words_in(text: str) -> list[str]:
    return [w for w in re.split(r"[^A-Za-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)) if w]


def pascal(text: str) -> str:
    name = "".join(w[0].upper() + w[1:] for w in words_in(text))
    return f"V{name}" if name[0].isdigit() else name


def snake(text: str) -> str:
    return "_".join(w.lower() for w in words_in(text))


def camel(text: str) -> str:
    head, *rest = text.split("_")
    return head + "".join(w.capitalize() for w in rest)


def notification_enum(typed: dict[str, str]) -> str:
    by_method = sorted(typed.items())
    case = {method: typed[method].removesuffix("Notification") for method, _ in by_method}
    variants = "\n".join(f"    {name} {{ value: {typed[method]} }}," for name, method in sorted({case[m]: m for m, _ in by_method}.items()))
    reads = "\n".join(
        f'    if method == "{method}" {{ return if (try std.json.decode_bytes<{name}>(params)) is .Ok(value) {{ .{case[method]} {{ value }} }} else {{ .Raw {{ params: raw_params(params) }} }} }}'
        for method, name in by_method
    )
    return f"""/// What a notification says. Every kind that a turn's stream can carry has a variant.
@derive(Eq)
pub enum NotificationPayload {{
{variants}
    /// A kind without a variant, a kind that this version doesn't know, or a known kind in another shape.
    Raw {{ params: std.json.Value }},
}}

priv fn payload_of(method: str, params: [u8]) -> NotificationPayload {{
{reads}
    .Raw {{ params: raw_params(params) }}
}}
"""


STRUCT = re.compile(r"^@derive\(std\.Json, Eq\)\n(?:@std\.Json\([^\n]*\)\n)?pub struct (\w+) \{(.*?)\}$", re.M | re.S)


MOST_COPIED_BYTES = 64


def mark_copies(text: str) -> str:
    """Derives Copy for every small record that holds nothing but numbers, flags and other such records."""
    records = {m[1]: re.findall(r"pub [\w#]+: ([^=,\n]+?)(?: =|,)", m[2]) for m in STRUCT.finditer(text)}
    size = {"i64": 8, "u64": 8, "f64": 8, "i32": 4, "u32": 4, "bool": 1}

    def size_of(kind: str) -> int:
        inner = kind.removeprefix("Option<").removesuffix(">")
        return size.get(inner, MOST_COPIED_BYTES + 1) + (8 if inner != kind else 0)

    while more := {name: total for name, kinds in records.items() if name not in size and (total := sum(map(size_of, kinds))) <= MOST_COPIED_BYTES}:
        size |= more
    return STRUCT.sub(lambda m: m[0].replace("@derive(", "@derive(Copy, ", 1) if m[1] in size else m[0], text)


def generate(source: Path) -> str:
    models = Models(source)
    typed, _ = models.notifications()
    roots = models.curated() + sorted(set(typed.values())) + EXTRA_MODELS
    body = mark_copies(models.emit_all(roots))
    header = """/// Models of the app-server protocol. Written by upstream/generate_models.py: don't edit by hand.
namespace codex

priv fn missing_model(name: str) -> std.json.Bad { std.json.Bad { at: 0, expected: name.clone(), found: .Missing } }

"""
    return header + notification_enum(typed) + "\n" + body


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    target = ROOT / "models.blood"
    text = generate(args.source)
    if args.check:
        if target.read_text() != text:
            print("models.blood is out of date: run upstream/generate_models.py", file=sys.stderr)
            return 1
        print("models.blood is up to date")
        return 0
    target.write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
