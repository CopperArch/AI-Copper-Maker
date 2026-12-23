"""An overview of a code base: its most used files, and what each one defines.

The idea is Aider's repository map: files are ranked like web pages, where
using a name counts as a link to the file that defines it.
"""
import re
from collections import Counter, defaultdict
from pathlib import Path

JUNK = {"node_modules", ".git", ".venv", "venv", "env", "__pycache__", ".cache", "dist", "build", "target", "vendor",
        ".gradle", ".idea", ".vscode", ".expo", ".next", "site-packages", "decompiled"}
MOST_FILES, MOST_BYTES = 3000, 400_000

_SCRIPT = (r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\*?\s+(\w+)"
           r"|^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:class|interface|enum)\s+(\w+)"
           r"|^(?:export\s+)?(?:const|let|var)\s+(\w+)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|\w+\s*=>)")
_TYPED = (r"^\s*(?:(?:public|private|protected|internal|static|final|abstract|sealed|partial|data|open|override|async|virtual|readonly)\s+)*"
          r"(?:(?:class|interface|enum|record|struct|object)\s+(\w+)|fun\s+(?:\w+\.)?(\w+)\s*\()"
          r"|^\s*(?:(?:public|private|protected|internal|static|final|override|async|virtual)\s+)+[\w<>\[\],.?]+\s+(\w+)\s*\(")
_C = r"^(?:class|struct|enum|namespace)\s+(\w+)[^;]*$|^(?!\s|return|else|#|typedef|using)[\w:<>*&,\s]+?[\s*&](\w+(?:::~?\w+)?)\s*\([^;]*$"
_PATTERNS = {
    (".py",): r"^\s*(?:async\s+)?def\s+(\w+)|^\s*class\s+(\w+)",
    (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".vue", ".svelte"): _SCRIPT,
    (".java", ".kt", ".cs", ".scala"): _TYPED,
    (".c", ".h", ".cc", ".cpp", ".hpp"): _C,
    (".go",): r"^func\s+(?:\([^)]*\)\s*)?(\w+)|^type\s+(\w+)",
    (".rs",): r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait|mod)\s+(\w+)",
    (".rb", ".php", ".lua", ".sh"): r"^\s*(?:(?:public|private|protected|static|local)\s+)*(?:def|function|class|module)\s+(?:self\.)?(\w+)",
    (".gd",): r"^\s*(?:static\s+)?func\s+(\w+)|^class_name\s+(\w+)",
}
_TESTS = re.compile(r"(?:^|/)(?:tests?|spec|__tests__)/|(?:^|/)test_|[._](?:test|spec)\.")
_RULES = {suffix: re.compile(rule, re.M) for suffixes, rule in _PATTERNS.items() for suffix in suffixes}


def _code_files(root: Path):
    """The code below a folder, leaving out what was installed or built."""
    folders, found = [root], 0
    while folders:
        try:
            entries = sorted(folders.pop(0).iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if entry.name not in JUNK:
                    folders.append(entry)
            elif entry.suffix.lower() in _RULES:
                yield entry
                found += 1
                if found == MOST_FILES:
                    return


def _ranks(links: dict[str, Counter], start: dict[str, float]) -> dict[str, float]:
    """PageRank: a file matters when files that matter use it."""
    total = sum(start.values())
    base = {name: value / total for name, value in start.items()}
    rank = dict(base)
    for _ in range(20):
        given = defaultdict(float)
        for source, targets in links.items():
            weight = sum(targets.values())
            for target, count in targets.items():
                given[target] += rank[source] * count / weight
        loose = 1 - sum(given.values())
        rank = {name: 0.15 * base[name] + 0.85 * (given[name] + loose * base[name]) for name in base}
    return rank


def code_map(root: Path, focus: str = "", limit: int = 7500) -> str:
    """The files that matter most, with the line numbers of what they define. `focus` favours files and names with those words."""
    definitions: dict[str, list[tuple[int, str, str]]] = {}
    words: dict[str, Counter] = {}
    for path in _code_files(root):
        try:
            if path.stat().st_size > MOST_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        name, lines, found = path.relative_to(root).as_posix(), text.splitlines(), []
        for match in _RULES[path.suffix.lower()].finditer(text):
            at = match.start(match.lastindex)
            number = text.count("\n", 0, at)
            found.append((number + 1, match.group(match.lastindex), lines[number].strip()[:140] if number < len(lines) else ""))
        definitions[name], words[name] = found, Counter(re.findall(r"[A-Za-z_]\w{2,}", text))
    if not definitions:
        return f"No code files found in {root}"

    homes = defaultdict(set)
    for name, found in definitions.items():
        if not _TESTS.search(name):  # what tests define is of use to nobody else
            for _, symbol, _ in found:
                homes[symbol].add(name)
    links, users = defaultdict(Counter), Counter()
    for name, used in words.items():
        for symbol in used.keys() & homes.keys():
            for home in homes[symbol] - {name}:
                # a short everyday name says little about which file is meant
                links[name][home] += used[symbol] ** 0.5 / len(homes[symbol]) ** 2 * (1 if len(symbol) > 7 else 0.1)
                users[home, symbol] += 1

    wanted = {w.lower() for w in re.findall(r"\w{3,}", focus)}

    def hits(text: str) -> int:
        return sum(w in text.lower() for w in wanted)
    # files about the task come first, then what they lean on
    about = {name: 1 + 20 * (3 * hits(name) + sum(bool(hits(symbol)) for _, symbol, _ in found)) for name, found in definitions.items()}
    rank = {name: value * about[name] ** 0.5 for name, value in _ranks(links, about).items()}

    out, size = [], 0
    ordered = sorted(definitions, key=lambda n: (-rank[n], n))
    for shown, name in enumerate(ordered):
        best = sorted(definitions[name], key=lambda d: (-hits(d[1]), -users[name, d[1]], d[0]))[:12]
        block = "\n".join([name, *(f"  {line}: {text}" for line, _, text in sorted(best))])
        if size + len(block) > limit:
            out.append(f"... and {len(ordered) - shown} more files. Give a subfolder as path, or words as focus, to see others.")
            break
        out.append(block)
        size += len(block) + 1
    return "\n".join(out)
