"""Run from a VS x64 developer shell with Python 3.10+ and LLVM on PATH."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import argparse
import json
import os
import re
import subprocess
import sys

ENGINE = Path(__file__).resolve().parents[1]
CONFIG = ENGINE / ".clang-tidy"
FILES = ("CommandSignature", "CommandAllocatorPool", "DescriptorHeap",
         "DynamicDescriptorHeap", "GpuBuffer", "LinearAllocator",
         "BuddyAllocator", "RootSignature", "CommandListManager")
BLOCK = {"C6001", "C6011", "C6101", "C6201", "C6385", "C6386", "C6387",
         "bugprone-use-after-move", "bugprone-dangling-handle",
         "bugprone-suspicious-memset-usage"}
MS = re.compile(r"^(.+?)\((\d+)(?:,\d+)?\)\s*:\s*warning (C\d+)\s*:\s*(.*)")
LLVM = re.compile(r"^(.+?):(\d+):\d+: warning: (.*) \[([^\]]+)\]$")


def parse(core, output):
    for line in output.splitlines():
        if m := MS.match(line):
            path, number, rule, msg = m.groups()
        elif m := LLVM.match(re.sub(r"\((\d+),(\d+)\): warning:", r":\1:\2: warning:", line)):
            path, number, msg, rule = m.groups()
        else:
            continue
        source = (core / path).resolve()
        if not source.is_relative_to(core):
            continue
        lines = source.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        code = lines[int(number)-1].strip() if 0 < int(number) <= len(lines) else ""
        # MSVC appends a line-number trace that changes when unrelated lines move.
        msg = re.sub(r":\s*Lines:.*$", "", msg).strip().replace(str(core), "<Core>")
        yield (source.relative_to(core).as_posix(), int(number), rule, msg, code)


def scan(engine, out):
    core = (engine / "Core").resolve()
    out.mkdir(parents=True, exist_ok=True)
    flags = ["/std:c++17", "/EHsc", "/MD", "/DUNICODE", "/D_UNICODE", "/DNDEBUG", "/DRELEASE",
             "/D_GAMING_DESKTOP", "/D__WRL_NO_DEFAULT_LIB__", "/I."]
    def run(pair):
        tool, name = pair
        src = name + ".cpp"
        if tool == "msvc":
            cmd = ["cl", "/nologo", "/FC", "/W4", "/analyze:only", "/c", *flags, src]
        else:
            cmd = ["clang-tidy", "--config-file=" + str(CONFIG), src, "--",
                   "--driver-mode=cl", *flags]
        p = subprocess.run(cmd, cwd=core, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, errors="replace")
        (out / f"{tool}-{name}.log").write_text(p.stdout, encoding="utf-8")
        if p.returncode:
            print(tool, src, "FAILED", p.returncode, flush=True)
            print("\n".join(x for x in p.stdout.splitlines() if "error" in x.lower())[:800])
        return p.returncode, list(parse(core, p.stdout))

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(run, [(t, n) for t in ("msvc", "tidy") for n in FILES]))
    if any(status for status, _ in results):
        raise SystemExit("Analysis incomplete. See individual logs.")
    rows = sorted({row for _, data in results for row in data})
    (out / "warnings.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
    for row in rows[:4]:
        print("Sample", row[:4])
    print("REPORT", out, len(results), "runs", len(rows), "warnings",
          Counter(r[2] for r in rows))
    return rows


def additions(base, head):
    def key(row):
        path, _, rule, msg, code = row
        return path, rule, msg, code
    known = Counter(map(key, base))
    for row in head:
        if known[key(row)]:
            known[key(row)] -= 1
        else:
            yield row



def verify_tools():
    """Check both diagnostic formats and the regression gate against disposable code."""
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as temp:
        core = Path(temp).resolve()
        source = core / "probe.cpp"
        source.write_text("""
#include <utility>
struct Item { int value; };
void consume(Item);
int moved() { Item item{42}; consume(std::move(item)); return item.value; }
int read_null() { int *p = nullptr; return *p; }
""", encoding="utf-8")
        for cmd, expected in [
            (["cl", "/nologo", "/FC", "/W4", "/analyze:only", "/c", source.name], "C6011"),
            (["clang-tidy", "--config-file=" + str(CONFIG), source.name, "--",
              "--driver-mode=cl", "/EHsc"], "bugprone-use-after-move"),
        ]:
            output = subprocess.check_output(cmd, cwd=core, stderr=subprocess.STDOUT,
                                             text=True, errors="replace")
            rows = list(parse(core, output))
            if not any(row[2] == expected and row[2] in BLOCK for row in additions([], rows)):
                raise SystemExit(f"Missing blocking diagnostic {expected}\n{output[:1600]}")
            shifted = [(p, n + 1, *rest) for p, n, *rest in rows]
            if list(additions(rows, shifted)) or len(list(additions(rows, rows + shifted))) != len(rows):
                raise SystemExit("Warning baseline comparison failed")
            print("PASS", expected, "and baseline checks")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", type=Path, help="MiniEngine directory in base checkout")
    parser.add_argument("--out", type=Path, default=Path("analysis-results"))
    args = parser.parse_args()
    subprocess.run(["clang-tidy", "--verify-config", "--config-file=" + str(CONFIG)], check=True)
    os.environ["VSLANG"] = "1033"
    verify_tools()
    head = scan(ENGINE, args.out / "head")
    if args.base:
        base = scan(args.base, args.out / "base")
        new = list(additions(base, head))
        (args.out / "new.json").write_text(json.dumps(new, indent=2), encoding="utf-8")
        for path, line, rule, msg, _ in new:
            print(f"MiniEngine/Core/{path}:{line} {rule} {msg}")
        blocked = sum(row[2] in BLOCK for row in new)
        print("TOTAL", len(new), "new,", blocked, "blocking")
        if summary := os.getenv("GITHUB_STEP_SUMMARY"):
            with open(summary, "a", encoding="utf-8") as report:
                print("## MiniEngine Core (x64)\n", file=report)
                print(f"{len(FILES)} translation units per tool, per revision. "
                      f"Base {len(base)}, head {len(head)}, new {len(new)}, blocking {blocked}.\n", file=report)
                print("| Rule | Head | New | Blocks on increase |\n|---|---:|---:|---|", file=report)
                counts = Counter(row[2] for row in head)
                delta = Counter(row[2] for row in new)
                for rule in sorted(counts):
                    print(f"| {rule} | {counts[rule]} | {delta[rule]} | {rule in BLOCK} |", file=report)
        sys.exit(int(bool(blocked)))
