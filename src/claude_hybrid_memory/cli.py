"""mem - the Claude memory store: read, write, audit and repair it, and run its hooks.

Flags such as --root and --json go before or after the command. `mem <command> --help`
describes one command. Enforces docs/format-spec.md.

Read
    mem find <words> [--territory T] [--all] [--superseded]   # PAST WINDOW flagged
    mem show <slug>|<territory> [--meta | --section H | --full] [--at REV]
    mem history <slug>
    mem index [--rebuild]
    mem events stats

Write
    mem new <slug> -d DESCRIPTION -v VOL|-s STATUS|--record [-g GROUP] [-t TERRITORY] < body
    mem verified <slug> -m WHAT-WAS-CHECKED      # the claim held; a drift is an Edit first
    mem no-split <slug> -m REASON          # a big file the user says stays whole
    mem supersede <old> <new>                    # `mem new` <new> first; relinks [[old]]
    mem mv SLUG... TERRITORY [--write]
    mem mv-territory OLD NEW [--write]
    mem archive TERRITORY|SLUG... --why TEXT [--as GROUP] [--write]
    mem link --territory T [--dir DIR] [--write] # point this repo at a territory

Audit and repair
    mem audit [--scan store|legacy|both] [--refine] [--at REV]
    mem links | fresh | budget | drift | dup | status   # one audit check each
    mem fix [--write] [--stamp-today]
    mem render [TERRITORY] [--check]
    mem render TERRITORY --adopt [--write]
    mem refine queue [--territory T] [--limit N] [--json]
    mem backfill-verified [--baseline-date TERRITORY=DATE ...] [--write]

Store history (the store's own git; never run git on it directly)
    mem commit [-m SUBJECT]
    mem log [PATH...] [-n N]
    mem diff [PATH...] [--stat]
    mem restore PATH... [--from REV]
    mem revert SHA...

Setup and hooks
    mem install [--dry-run] [--dev]
    mem hook session-start | post-tool | session-end [--root DIR]
    mem migrate inventory | summarize | summaries | map | apply | undo | volatility

Exit codes: 0 clean, 1 findings at error level, 2 tool error.
"""

from __future__ import annotations

import sys

HOOKS = ("session-start", "prompt-sync", "post-tool", "session-end")


def _hook(args: list[str], t0: float | None = None) -> int:
    """Run a hook. Never breaks a session: any failure exits 0 with nothing printed.

    `--root DIR` points it at another store (CLAUDE_MEMORY_STORE, which the hook modules
    read on import), so a scratch store can be exercised end to end."""
    try:
        if "--root" in args:
            import os

            i = args.index("--root")
            if i + 1 < len(args):
                os.environ["CLAUDE_MEMORY_STORE"] = args[i + 1]
            args = args[:i] + args[i + 2 :]
        if args == ["session-start"]:
            from claude_hybrid_memory.hooks import session_start

            return session_start.main()
        if args == ["prompt-sync"]:
            return 0  # bin/mem does the pull itself, in sh; nothing is left for Python
        if args == ["post-tool"]:
            from claude_hybrid_memory.hooks import post_tool

            return post_tool.main(t0)
        if args == ["session-end"]:
            from claude_hybrid_memory.hooks import session_end

            return session_end.main()
        print(
            f"mem hook: unknown event {' '.join(args)!r}; known: {', '.join(HOOKS)}",
            file=sys.stderr,
        )
        return 0
    except Exception:
        return 0


def _run(argv: list[str]) -> int:
    import argparse
    import datetime as dt
    from pathlib import Path

    from claude_hybrid_memory.findings import report
    from claude_hybrid_memory.store import LEGACY, STORE, Memory, scan_legacy, scan_store

    if not argv or argv[0] not in AUDIT_COMMANDS:
        print(
            f"mem: unknown command {argv[0] if argv else ''!r}; `mem --help` lists them",
            file=sys.stderr,
        )
        return 2
    cmd = argv[0]
    ap = argparse.ArgumentParser(prog=f"mem {cmd}", description=AUDIT_COMMANDS[cmd])
    ap.add_argument("--root", type=Path, default=STORE, help=f"store root (default {STORE})")
    ap.add_argument("--legacy", type=Path, default=LEGACY, help="legacy projects dir")
    ap.add_argument("--json", action="store_true")
    if cmd == "link":
        ap.add_argument(
            "--territory",
            "-t",
            required=True,
            help="the territory to point this repo at, e.g. console/tools",
        )
        ap.add_argument(
            "--dir", type=Path, default=None, help="the repo checkout to point at it (default: cwd)"
        )
        ap.add_argument(
            "--write",
            action="store_true",
            help="make the link and add the repo to the territory's members: "
            "(default: a dry run that says what it would do)",
        )
    else:
        ap.add_argument("--scan", choices=["store", "legacy", "both"], default="both")
        if cmd != "fix":
            ap.add_argument(
                "--territory", "-t", help="only findings in this territory (and those under it)"
            )
            ap.add_argument(
                "--changed",
                action="store_true",
                help="only findings on files changed since the store's last "
                "commit, which is this session's writes: the store commits "
                "at session end",
            )
    if cmd == "fix":
        ap.add_argument(
            "--write",
            action="store_true",
            help="apply the fixes (default: a dry run that lists them)",
        )
        ap.add_argument(
            "--stamp-today",
            action="store_true",
            help="set last_verified to today where absent. Only when the claims "
            "were genuinely just verified; mtime is never used.",
        )
    if cmd == "audit":
        ap.add_argument(
            "--refine",
            action="store_true",
            help="include the refine-only findings (index size, degraded renders, "
            "field vocabulary) a plain audit leaves to the refine queue",
        )
    ap.add_argument(
        "--at",
        metavar="REV",
        help="check the store as it was at this commit (read-only commands only)",
    )
    a = ap.parse_args(argv[1:])
    a.command = cmd
    for k, v in (
        ("scan", "both"),
        ("write", False),
        ("stamp_today", False),
        ("changed", False),
        ("refine", False),
        ("at", None),
        ("territory", None),
        ("dir", None),
    ):
        if not hasattr(a, k):
            setattr(a, k, v)
    if (
        a.territory
        and cmd != "link"
        and not (a.root / "territories" / a.territory.strip("/") / "MEMORY.md").is_file()
    ):
        print(
            f"no territory {a.territory!r} (no territories/{a.territory}/MEMORY.md)",
            file=sys.stderr,
        )
        return 2
    if a.at:
        return _run_at(a, argv)

    today = dt.date.today()
    mems: list[Memory] = []
    routers: dict = {}
    if a.scan in ("store", "both") and a.root.is_dir():
        m, r = scan_store(a.root)
        mems += m
        routers.update(r)
    if a.scan in ("legacy", "both"):
        m, r = scan_legacy(a.legacy)
        mems += m
        routers.update(r)

    if a.command == "link":
        if not a.territory:
            print("link requires --territory", file=sys.stderr)
            return 2
        if a.root.resolve() != STORE.resolve() and a.legacy.resolve() == LEGACY.resolve():
            # A scratch store with the real projects dir would symlink a real silo at the
            # scratch copy: the one way an eval under --root wrote outside it (2026-11-04).
            print(
                f"refused: --root is {a.root} but --legacy is the real {LEGACY}; pass "
                "--legacy too, so the link lands beside the store it points at",
                file=sys.stderr,
            )
            return 2
        from claude_hybrid_memory.silos import do_link

        return report(do_link(a.root, a.legacy, a.territory, a.dir or Path.cwd(), a.write), a.json)

    if not mems:
        print(
            f"no memory files found (store={a.root}, legacy={a.legacy}, scan={a.scan})",
            file=sys.stderr,
        )
        if a.json:
            print("[]")
        return 0

    from claude_hybrid_memory import audit

    c = a.command
    if c == "fix":
        from claude_hybrid_memory.fix import do_fix

        f = do_fix(mems, routers, a.write, a.stamp_today)
    elif c == "links":
        f = audit.check_links(mems, routers, audit.superseded_paths(a.root))
    elif c == "fresh":
        f = audit.check_freshness(mems, today, audit.superseded_paths(a.root))
    elif c == "budget":
        f = audit.check_budget(a.root, mems)
    elif c == "drift":
        f = audit.check_router_drift(
            mems, routers, audit.superseded_paths(a.root)
        ) + audit.check_exports(a.root, routers)
    elif c == "dup":
        from claude_hybrid_memory.audit.dup import check_near

        f = audit.check_dup(mems) + (check_near(a.root) if a.scan != "legacy" else [])
    elif c == "status":
        f = audit.check_silos(a.legacy, a.root)
    else:  # audit
        f = audit.run_all(mems, routers, a.root, a.legacy, today)
        if not a.refine:
            from claude_hybrid_memory.spec import REFINE_CODES

            f = [x for x in f if x.code not in REFINE_CODES]
        if a.territory:
            f = _in_territory(f, a.root, a.territory)
        if a.changed:
            f = _in_changed(f, a.root)
            if f is None:
                return 2
        hdr = (
            f"scanned {len(mems)} memory files, {len(routers)} routers "
            f"({sum(1 for m in mems if m.scope == 'store')} store, "
            f"{sum(1 for m in mems if m.scope == 'legacy')} legacy)"
        )
        print(hdr, file=sys.stderr if a.json else sys.stdout)
    if a.territory and c != "audit":
        f = _in_territory(f, a.root, a.territory)
    if a.changed and c != "audit":
        f = _in_changed(f, a.root)
        if f is None:
            return 2
    return report(f, a.json)


def _in_changed(findings, root):
    """The findings on files the store's next commit would take; None, said on stderr,
    when the store has no history to compare with."""
    import os

    from claude_hybrid_memory import storegit

    real = os.path.realpath(root)
    if not storegit.is_repo(type(root)(real)):
        print(
            f"--changed needs the store's history; {real} is not a git repository", file=sys.stderr
        )
        return None
    pend = {
        os.path.normpath(os.path.join(real, p.strip('"')))
        for p in storegit.pending(type(root)(real))
    }
    return [x for x in findings if os.path.realpath(str(x.path)) in pend]


def _in_territory(findings, root, territory: str):
    """The findings whose path lies in `territory` or under it."""
    import os

    base = os.path.realpath(root / "territories" / territory.strip("/"))
    return [
        x
        for x in findings
        if os.path.realpath(str(x.path)) == base
        or os.path.realpath(str(x.path)).startswith(base + os.sep)
    ]


AUDIT_COMMANDS = {
    "audit": "Every check over the store (and legacy silos), at error/warn/info.",
    "fix": (
        "Autofix what is mechanical (slugs, quoting, obsolete fields), report what is "
        "not. Dry run unless --write."
    ),
    "links": "Wikilinks and index links that resolve to nothing.",
    "fresh": "Memories past their check-on-use window (volatility vs last_verified).",
    "budget": "The always-loaded layer's size against its token budget.",
    "drift": "Routers and EXPORTS against what the territories actually hold.",
    "dup": (
        "Duplicate hints, never verdicts: description overlap across territories, plus "
        "the BM25 near-duplicate pass over every live memory (about 2.5 s)."
    ),
    "status": "Migration state of legacy silos, plus silos whose working directory is gone.",
    "link": "Point this repo's silo at a territory, so its MEMORY.md auto-loads here.",
}

CACHE_COMMANDS = ("index", "find", "show", "history", "supersede", "verified", "no-split")
GIT_COMMANDS = ("commit", "log", "diff", "restore", "revert")


def _render(argv: list[str]) -> int:
    """`mem render`: ALWAYS.md, and the generated MEMORIES section of each adopted index."""
    import argparse
    import json
    from pathlib import Path

    from claude_hybrid_memory import render
    from claude_hybrid_memory.findings import report
    from claude_hybrid_memory.store import STORE

    ap = argparse.ArgumentParser(prog="mem render")
    ap.add_argument("territory", nargs="?", help="one territory, e.g. console/tools")
    ap.add_argument("--root", type=Path, default=STORE, help=f"store root (default {STORE})")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="write nothing; flag stale renders and indexes past the line cap",
    )
    mode.add_argument(
        "--adopt",
        action="store_true",
        help="migrate a hand-written index: a dry run unless --write",
    )
    ap.add_argument("--write", action="store_true", help="adopt: apply it")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not (a.root / "territories").is_dir():
        print(f"no territories under {a.root}", file=sys.stderr)
        return 2
    if a.territory and not (a.root / "territories" / a.territory / "MEMORY.md").is_file():
        print(f"no territory {a.territory!r} (no MEMORY.md under territories/)", file=sys.stderr)
        return 2
    if a.write and not a.adopt:
        print("--write goes with --adopt; a plain `mem render` always writes", file=sys.stderr)
        return 2

    if a.check:
        return report(render.check(a.root, [a.territory] if a.territory else None), a.json)

    if a.adopt:
        if not a.territory:
            print("--adopt takes one territory", file=sys.stderr)
            return 2
        try:
            ad = render.adopt(a.root, a.territory)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        if a.write:
            n = render.write_adoption(a.root, ad)
            print(
                f"{a.territory}: rendered, {ad.before} -> {ad.after_lines} lines; "
                f"`group:` written into {n} memories"
            )
            return 0
        if a.json:
            keep = {k: v for k, v in ad.__dict__.items() if k not in ("after", "lines")}
            print(
                json.dumps(
                    {
                        **keep,
                        "after_lines": ad.after_lines,
                        "lines": [ln.__dict__ for ln in ad.lines],
                    },
                    indent=2,
                )
            )
            return 0
        _adoption_report(ad, render)
        return 0

    names = [a.territory] if a.territory else render.rendered(a.root)
    if a.territory and a.territory not in render.rendered(a.root):
        print(
            f"{a.territory} is not rendered yet; `mem render {a.territory} --adopt` first",
            file=sys.stderr,
        )
        return 2
    from claude_hybrid_memory.audit.relations import store_graph
    from claude_hybrid_memory.hooks import session_start

    if not a.territory:
        for terr, was, now in render.router_counts(a.root):
            print(f"ROUTER.md: {terr} ({was}) -> ({now})")
        changed = session_start.write_always(a.root)
        print(f"{session_start.ALWAYS}: {'re-rendered' if changed else 'unchanged'}")
    sup = store_graph(a.root).superseded()
    for n in names:
        old, new = render.render(a.root, n, True, sup)
        print(f"{n}: {'re-rendered' if old != new else 'unchanged'}, {new.count(chr(10))} lines")
    if not names:
        print("no territory is rendered yet; adopt one with `mem render <territory> --adopt`")
    return 0


def _adoption_report(ad, render) -> None:
    gap = [ln for ln in ad.lines if ln.missing]
    print(f"{ad.territory}: adoption dry run. Nothing is written; --write applies it.\n")
    mem = render.memory_lines(ad.after)
    over = mem - render.MEM_WARN
    print(
        f"Lines: {ad.before} now -> {ad.after_lines} rendered (harness cap {render.LINE_CAP}); "
        f"MEMORIES section {mem} (target {render.MEM_WARN}, cap {render.MEM_CAP})"
        + (f": {over} over target." if over > 0 else ".")
    )
    if ad.after_lines > render.LINE_CAP:
        print(
            f"  The file is past the harness's {render.LINE_CAP} lines: the tail is never loaded."
        )
    if over > 0:
        print(
            f"  Each memory marked `tier: record` (or HISTORICAL) moves into its group's one "
            f"`{render.RECORDS}:` line,\n  so about {over} more such memories reach the target."
        )
    if ad.compact:
        print(f"  Already compact: {', '.join(ad.compact)}")
    print(
        f"\nGroups, in order ({len(ad.groups)}), written as `groups:` in MEMORY.md and "
        "`group:` on each memory:"
    )
    for g in ad.groups:
        print(f"  {sum(1 for ln in ad.lines if ln.group == g):3d}  {g}")
    print("\nWithin a group, memories sort by slug; the hand-written order is not kept.")
    print(
        f"\nIndex lines saying something the description does not: {len(gap)} of "
        f"{len(ad.lines)}, most missing words first.\nThe rendered line is the "
        "description; fold in what matters, or let it go.\n"
    )
    for ln in sorted(gap, key=lambda ln: (-len(ln.missing), ln.slug)):
        print(f"{ln.slug}  [{ln.group or render.OTHER}]")
        print(f"  index: [{ln.title}] {ln.gloss}")
        print(f"  desc:  {ln.description}")
        print(f"  missing: {', '.join(ln.missing)}\n")
    done = [ln.slug for ln in ad.lines if not ln.missing]
    if done:
        print(f"Already covered by the description ({len(done)}): {', '.join(done)}\n")
    for title, items in (
        ("Prose in the section, which the render drops", ad.prose),
        ("Index links to files that do not exist (dropped)", ad.ghosts),
        (
            f"Memories with no index line (rendered under their group:, else {render.OTHER})",
            ad.unlisted,
        ),
        ("Superseded memories (dropped)", ad.superseded),
    ):
        if items:
            print(f"{title}:")
            for x in items:
                print(f"  {x}")
            print()


def _install(argv: list[str]) -> int:
    """`mem install`: stand up or repair the store behind the plugin (setup.md)."""
    import argparse
    from pathlib import Path

    from claude_hybrid_memory import install
    from claude_hybrid_memory.findings import report
    from claude_hybrid_memory.store import STORE

    ap = argparse.ArgumentParser(
        prog="mem install",
        description=install.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="report what would change; write nothing"
    )
    ap.add_argument("--root", type=Path, default=STORE, help=f"store root (default {STORE})")
    ap.add_argument(
        "--repo",
        type=Path,
        default=install.REPO,
        help=f"the plugin checkout, for templates/ and skills/ (default {install.REPO})",
    )
    ap.add_argument(
        "--claude-dir",
        type=Path,
        default=install.CLAUDE,
        help=f"Claude Code's config dir (default {install.CLAUDE})",
    )
    ap.add_argument(
        "--mem",
        type=Path,
        default=install.MEM,
        help=f"the shim the hooks run (default {install.MEM})",
    )
    ap.add_argument(
        "--dev",
        action="store_true",
        help="load --repo as the plugin, via a symlink in ~/.claude/skills",
    )
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not (a.repo / "templates").is_dir():
        print(
            f"{a.repo} has no templates/; pass --repo <claude-hybrid-memory checkout>",
            file=sys.stderr,
        )
        return 2
    return report(
        install.run(a.root, a.repo, a.claude_dir, a.mem.absolute(), a.dry_run, a.dev), a.json
    )


def _migrate(argv: list[str]) -> int:
    """`mem migrate`: fast adoption, docs/fast-adoption.md. Stages 1 and 2 so far."""
    import argparse
    import json
    from pathlib import Path

    from claude_hybrid_memory.migrate import inventory, summarize
    from claude_hybrid_memory.store import LEGACY, STORE

    ap = argparse.ArgumentParser(prog="mem migrate")
    ap.add_argument(
        "stage",
        choices=["inventory", "summarize", "summaries", "map", "apply", "undo", "volatility"],
    )
    ap.add_argument("--root", type=Path, default=STORE, help=f"store root (default {STORE})")
    ap.add_argument("--legacy", type=Path, default=LEGACY, help="legacy projects dir")
    ap.add_argument(
        "--source",
        type=Path,
        action="append",
        help="a memory directory to adopt (default: every pending silo)",
    )
    ap.add_argument("--silo", action="append", help="only silos whose name contains this")
    ap.add_argument("--jobs", type=int, default=summarize.JOBS, help="parallel processes")
    ap.add_argument("--model", default=summarize.MODEL)
    ap.add_argument("--force", action="store_true", help="re-summarize cached results too")
    ap.add_argument("--dry-run", action="store_true", help="summarize: say what would run")
    ap.add_argument(
        "--rebuild",
        action="store_true",
        help="map: redraft the plan; the old one is kept as plan.prev.yaml",
    )
    ap.add_argument("--approve", action="store_true", help="map: approve the plan as it is")
    ap.add_argument("--territory", "-t", help="volatility: only this territory (or below it)")
    ap.add_argument(
        "--write", action="store_true", help="volatility: land the cached verdicts in the store"
    )
    ap.add_argument(
        "--sample",
        type=int,
        default=15,
        help="volatility: random verdicts to show for a spot check",
    )
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    if a.stage == "volatility":
        return _volatility(a)
    if a.stage == "undo":
        return _undo(a)
    if a.stage == "apply":
        return _apply(a)
    sources = (
        [s.expanduser().resolve() for s in a.source]
        if a.source
        else inventory.pending_silos(a.legacy)
    )
    inv = inventory.build(a.root, sources)
    out = inventory.write(a.root, inv)
    if a.stage == "inventory":
        if a.json:
            print(json.dumps(inv, indent=1, ensure_ascii=False))
            return 0
        for s in inv["silos"]:
            fs = [f for f in inv["files"] if f["silo"] == s["silo"]]
            flags = [
                f"{n} {k}"
                for k, n in (
                    ("mention other repos", sum(1 for f in fs if f["repos"])),
                    ("near-duplicates", sum(1 for f in fs if f["duplicates"])),
                    ("live claims", sum(1 for f in fs if f["live_claims"])),
                    ("split candidates", sum(1 for f in fs if f["split_candidate"])),
                )
                if n
            ]
            print(
                f"{s['repo'] or s['silo']}: {len(fs)} files"
                + ("" if s["workdir"] else ", not on this disk")
                + (f", MIXED STATE {s['mixed_state']}" if s["mixed_state"] else "")
                + (f"; {', '.join(flags)}" if flags else "")
            )
        print(f"\n{len(inv['silos'])} silos, {len(inv['files'])} files -> {out}")
        return 0

    router = (
        (a.root / "ROUTER.md").read_text(encoding="utf-8")
        if (a.root / "ROUTER.md").is_file()
        else ""
    )
    jobs = summarize.jobs_for(inv, router, a.silo)
    if not jobs:
        print("nothing to summarize", file=sys.stderr)
        return 2
    have = summarize.cached(a.root, jobs, a.model)
    if a.stage == "summaries":
        return _summaries(jobs, have, a.json)
    if a.stage == "map":
        return _map(a, inv, have, router)
    todo = [j for j in jobs if a.force or have.get(j.id, {}).get("status") != "ok"]
    if a.dry_run:
        print(
            f"{len(todo)} to run, {len(jobs) - len(todo)} cached, model {a.model}, "
            f"about ${0.02 * len(todo):.2f}"
        )
        for j in todo:
            print(f"  {j.kind:4}  {j.id}")
        return 0

    def progress(n, total, r):
        how = (
            "cached" if r["cached"] else f"{r.get('ms', 0) / 1000:.1f}s ${r.get('cost_usd', 0):.3f}"
        )
        err = f"  {r.get('error', '')[:100]}" if r["status"] != "ok" else ""
        print(f"[{n}/{total}] {r['status']:6} {r['id'][-60:]}  {how}{err}", file=sys.stderr)

    res = summarize.run(a.root, jobs, a.model, a.jobs, a.force, progress)
    ran = [r for r in res if not r["cached"]]
    failed = [r for r in res if r["status"] != "ok"]
    print(
        f"{len(res)} summaries: {len(ran)} run, {len(res) - len(ran)} cached, "
        f"{len(failed)} failed; ${sum(r.get('cost_usd', 0) for r in ran):.2f}, "
        f"{sum(r.get('tokens_in', 0) for r in ran):,} tokens in, "
        f"{sum(r.get('tokens_out', 0) for r in ran):,} out"
    )
    return 1 if failed else 0


def _volatility(a) -> int:
    """`mem migrate volatility`: classify every memory with no volatility, then land it.

    Without --write it runs the classifier (cached) and shows the result; nothing in the
    store changes. --write lands the cached verdicts and runs nothing new, so what lands is
    exactly what was shown."""
    import collections
    import json
    import random

    from claude_hybrid_memory import storegit
    from claude_hybrid_memory.migrate import summarize
    from claude_hybrid_memory.migrate import volatility as V

    ts = V.targets(a.root, a.territory)
    jobs = [V.job(t) for t in ts]
    by = {t.rel: t for t in ts}
    if not jobs:
        print(
            "nothing to classify: every memory has a volatility, a status that implies one, "
            "or is a record"
        )
        return 0
    have = summarize.cached(a.root, jobs, a.model, V.SUBDIR)
    todo = [j for j in jobs if a.force or have.get(j.id, {}).get("status") != "ok"]
    if a.dry_run:
        print(
            f"{len(jobs)} to classify: {len(todo)} to run, {len(jobs) - len(todo)} cached, "
            f"model {a.model}, about ${0.015 * len(todo):.2f}"
        )
        for terr, n in sorted(collections.Counter(t.territory for t in ts).items()):
            print(f"  {terr}: {n}")
        return 0
    if a.write:
        if todo:
            print(
                f"{len(todo)} have no cached verdict; run without --write first, look at the "
                "result, then land it",
                file=sys.stderr,
            )
            return 2
        if storegit.pending(a.root):
            print(
                "the store has uncommitted changes; `mem commit` them first so this lands "
                "as its own commit",
                file=sys.stderr,
            )
            return 2
        verdicts = {j.id: have[j.id]["summary"]["volatility"] for j in jobs}
        skipped, c = V.apply(a.root, verdicts)
        for f in skipped:
            print(f"  left untouched, frontmatter would not read back: {f}")
        if c:
            print(f"{c.status}: {c.detail}" + (f" ({c.sha})" if c.sha else ""))
            return 0 if c.status == "committed" else 2
        return 0

    def progress(n, total, r):
        how = (
            "cached" if r["cached"] else f"{r.get('ms', 0) / 1000:.1f}s ${r.get('cost_usd', 0):.3f}"
        )
        got = r["summary"]["volatility"] if r["status"] == "ok" else r.get("error", "")[:100]
        print(f"[{n}/{total}] {r['status']:6} {got:6} {r['id'][-70:]}  {how}", file=sys.stderr)

    res = summarize.run(a.root, jobs, a.model, a.jobs, a.force, progress, V.SUBDIR)
    ran = [r for r in res if not r["cached"]]
    ok = [r for r in res if r["status"] == "ok"]
    failed = [r for r in res if r["status"] != "ok"]
    if a.json:
        print(
            json.dumps(
                [{"path": r["id"], **r["summary"]} for r in ok], indent=1, ensure_ascii=False
            )
        )
        return 1 if failed else 0
    print(
        f"{len(res)} classified: {len(ran)} run, {len(res) - len(ran)} cached, "
        f"{len(failed)} failed; ${sum(r.get('cost_usd', 0) for r in ran):.2f}"
    )
    dist = collections.Counter(r["summary"]["volatility"] for r in ok)
    print("  " + ", ".join(f"{k} {dist[k]}" for k in ("stable", "slow", "live")))
    per = collections.defaultdict(collections.Counter)
    for r in ok:
        per[by[r["id"]].territory][r["summary"]["volatility"]] += 1
    for terr, c in sorted(per.items()):
        print(f"  {terr}: " + ", ".join(f"{k} {c[k]}" for k in ("stable", "slow", "live") if c[k]))
    pick = random.sample(ok, min(a.sample, len(ok)))
    if pick:
        print(f"\n{len(pick)} at random, to spot-check:")
        for r in sorted(pick, key=lambda r: r["id"]):
            t = by[r["id"]]
            desc = str(t.mem.meta.get("description") or "")[:100]
            print(
                f"  {r['summary']['volatility']:6} {t.territory}/{t.mem.slug}\n"
                f"         {desc}\n         why: {r['summary']['why']}"
            )
    for r in failed:
        print(f"  FAILED {r['id']}: {r.get('error', '')[:160]}")
    print("\nNothing written. `mem migrate volatility --write` lands these verdicts as-is.")
    return 1 if failed else 0


def _map(a, inv: dict, have: dict, router: str) -> int:
    """`mem migrate map`: draft, check and approve the territory map (fast-adoption §6)."""
    import json

    from claude_hybrid_memory.migrate import plan as P

    plan = P.load(a.root)
    if plan is None or a.rebuild:
        if plan is not None:
            P.path(a.root).replace(P.path(a.root).with_name("plan.prev.yaml"))
        plan = P.draft(a.root, inv, have, router)
        P.write(a.root, plan)
        print(f"drafted {P.path(a.root)}")
    errs = P.check(plan, inv, a.root)
    if a.approve and not errs:
        plan = P.approve(plan)
        P.write(a.root, plan)
    if a.json:
        print(
            json.dumps(
                {"plan": plan, "problems": errs, "approved": P.is_approved(plan)},
                indent=1,
                ensure_ascii=False,
            )
        )
        return 1 if errs else 0
    print("\n".join(P.table(plan, inv)))
    for e in errs:
        print(f"PROBLEM  {e}")
    if errs:
        print(f"\n{len(errs)} problem(s) to fix in {P.path(a.root)} before approving")
        return 1
    if P.is_approved(plan):
        print(f"\napproved {plan['approved']['at']}; stage 4 may land it")
    elif plan.get("approved"):
        print("\nedited since it was approved: review, then mem migrate map --approve")
    else:
        print(f"\nnot approved. Review {P.path(a.root)}, then mem migrate map --approve")
    return 0


def _apply(a) -> int:
    """`mem migrate apply`: land the approved plan (fast-adoption §7)."""
    from claude_hybrid_memory import links
    from claude_hybrid_memory.migrate import apply, inventory
    from claude_hybrid_memory.migrate import plan as P

    plan = P.load(a.root)
    if plan is None:
        print("no plan: mem migrate map", file=sys.stderr)
        return 2
    # the plan was drawn up against the silos as they were; landed ones are no longer
    # pending, so the inventory it is checked against includes every silo it names
    names = {s["silo"] for s in plan["silos"]}
    sources = [
        d / "memory.premigration" if links.is_link(d / "memory") else d / "memory"
        for d in (a.legacy / n for n in sorted(names))
    ]
    inv = inventory.build(a.root, [s for s in sources if s.is_dir()])

    def progress(silo, rec):
        print(
            f"landed {silo} -> {rec['territory']}: {rec['files']} files, commits "
            f"{', '.join(rec['commits'])}"
        )
        for n in rec["notes"]:
            print(f"   {n}")

    out, errs = apply.run(a.root, plan, inv, a.legacy, a.silo, a.dry_run, progress)
    if a.dry_run:
        for la in out:
            print(f"{la['silo']} -> {la['territory']}")
            for file, slug, action in la["files"]:
                print(f"   {action:8} {file} -> {slug}.md")
    for e in errs:
        print(f"STOP  {e}", file=sys.stderr)
    if not errs and not a.dry_run:
        print(f"\n{len(out)} silo(s) landed; mem status should show them migrated")
        if out:
            print(
                "next: `mem migrate volatility` classifies what they landed; look at the "
                "sample, then `--write`"
            )
    return 1 if errs else 0


def _undo(a) -> int:
    from claude_hybrid_memory.migrate import apply

    log = apply.applied(a.root)
    hits = [s for s in log if a.silo and any(x in s for x in a.silo)]
    if len(hits) != 1:
        print(
            f"name exactly one landed silo with --silo; matches: {hits or 'none'}", file=sys.stderr
        )
        return 2
    try:
        print(f"{hits[0]}: {apply.undo(a.root, hits[0], a.legacy)}")
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        return 1
    return 0


def _summaries(jobs, have: dict, as_json: bool) -> int:
    """The compact table stage 3 reads: one line per silo, one per file."""
    import json

    if as_json:
        print(
            json.dumps(
                [have.get(j.id, {"id": j.id, "kind": j.kind, "status": "missing"}) for j in jobs],
                indent=1,
                ensure_ascii=False,
            )
        )
        return 0
    # jobs run silos first; the table reads silo by silo
    rank = {j.id: i for i, j in enumerate(jobs) if j.kind == "silo"}
    for j in sorted(
        jobs,
        key=lambda j: (
            rank.get(j.id.rsplit("/", 1)[0] if j.kind == "file" else j.id, 0),
            j.kind != "silo",
        ),
    ):
        r = have.get(j.id)
        s = (r or {}).get("summary")
        if j.kind == "silo":
            print(f"\n## {j.id}")
            if s:
                home = s["territory_existing"] or f"NEW {s['territory_new']}"
                print(f"   -> {home}  ({s['mode']}, {s['confidence']})  {s['subject']}")
                print(f"   {s['summary']}")
            continue
        name = j.id.rsplit("/", 1)[-1]
        if not s:
            print(f"   {name}: {(r or {}).get('status', 'missing')}")
            continue
        tags = [s["description_verdict"], s["kind"], *s["shape"]]
        if s["verify"]:
            tags.append(f"verify x{len(s['verify'])}")
        if s["territory_hint"]:
            tags.append(f"-> {s['territory_hint']}")
        if s["obsolete"]["likely"]:
            tags.append("OBSOLETE?")
        if s["confidence"] != "high":
            tags.append(f"{s['confidence']} confidence")
        print(f"   {name}  [{', '.join(tags)}]\n      {s['conclusion']}")
    missing = sum(1 for j in jobs if (have.get(j.id) or {}).get("status") != "ok")
    if missing:
        print(f"\n{missing} of {len(jobs)} not summarized yet: mem migrate summarize")
    return 0


def _store_paths(root, specs: list[str]) -> tuple[list[str], list[str]]:
    """Store-relative paths for specs that are a path, a territory, or a memory."""
    from claude_hybrid_memory import cache

    out, bad, conn = [], [], None
    for p in specs:
        if (root / p).exists():
            out.append(p)
        elif (root / "territories" / p.strip("/")).is_dir():
            out.append(f"territories/{p.strip('/')}")
        else:
            if conn is None:
                conn = cache.connect(root)
                cache.refresh(conn, root)
            rows = cache.resolve(conn, p)
            if len(rows) == 1:
                out.append(rows[0][0])
            else:
                bad.append(p)
    return out, bad


def _storegit(argv: list[str]) -> int:
    """`mem commit | log | diff | restore | revert`: git on the store, and only the store
    (direction §16.1)."""
    import argparse
    import json
    import os
    from pathlib import Path

    from claude_hybrid_memory import storegit
    from claude_hybrid_memory.store import STORE

    cmd, rest = argv[0], argv[1:]
    ap = argparse.ArgumentParser(prog=f"mem {cmd}")
    ap.add_argument("--root", type=Path, default=STORE, help=f"store root (default {STORE})")
    if cmd == "commit":
        ap.add_argument("-m", dest="subject", help="subject line; the body is still generated")
        ap.add_argument("--json", action="store_true")
    elif cmd == "revert":
        ap.add_argument(
            "shas",
            nargs="+",
            metavar="SHA",
            help="store commits to undo, e.g. a checkpoint a `--write` printed",
        )
        ap.add_argument("--json", action="store_true")
    elif cmd == "restore":
        ap.add_argument("paths", nargs="+", help="files or directories, store-relative or absolute")
        ap.add_argument("--from", dest="rev", default="HEAD", help="commit to restore from")
        ap.add_argument("--json", action="store_true")
    else:
        ap.add_argument("paths", nargs="*", help="store-relative or absolute paths")
        if cmd == "log":
            ap.add_argument("-n", type=int, default=20)
        else:
            ap.add_argument("--stat", action="store_true")
    a = ap.parse_args(rest)
    root = Path(os.path.realpath(a.root))
    if not storegit.is_repo(root):
        print(f"{root} is not a git repository (setup.md step 1b)", file=sys.stderr)
        return 2

    if cmd == "commit":
        r = storegit.commit(
            root, "mem commit", os.environ.get("CLAUDE_CODE_SESSION_ID", ""), a.subject
        )
        if a.json:
            print(json.dumps(r.__dict__))
        else:
            print(f"{r.sha}  {r.detail}" if r.sha else f"{r.status}: {r.detail}")
        return 0 if r.status in ("committed", "clean") else 1
    if cmd == "revert":
        r = storegit.revert(root, a.shas)
        if a.json:
            print(json.dumps(r.__dict__))
        else:
            print(
                f"{r.sha}  {r.detail}" if r.sha else f"{r.status}: {r.detail}",
                file=sys.stdout if r.status == "committed" else sys.stderr,
            )
        return 0 if r.status == "committed" else 1
    paths = [
        Path(os.path.relpath(os.path.realpath(p), root)).as_posix() if os.path.isabs(p) else p
        for p in a.paths
    ]
    if cmd in ("log", "diff"):
        # `mem log cards/cairn` and `mem log cairn-status` as a session types them, not only
        # store-relative paths. A name that is none of these says so: an empty log read as
        # "no history" (eval 2026-11-04).
        paths, bad = _store_paths(root, paths)
        if bad:
            print(
                f"no store path, territory or memory {', '.join(map(repr, bad))}", file=sys.stderr
            )
            return 2
    if cmd == "restore":
        r = storegit.restore(root, paths, a.rev)
        if a.json:
            print(json.dumps(r.__dict__))
        elif r.status != "restored":
            print(f"nothing restored: {r.detail}", file=sys.stderr)
        else:
            if r.snapshot:
                print(f"{r.snapshot}  committed first, so what this overwrote stays in history")
            for f in r.changed:
                print(f"restored   {f}")
            for f in r.unchanged:
                print(f"unchanged  {f}")
        return 0 if r.status == "restored" else 1
    if cmd == "log":
        return storegit.passthrough(
            root, "log", f"-n{a.n}", "--date=short", "--format=%ad  %h  %s", "--", *paths
        )
    rc = storegit.passthrough(root, "diff", "HEAD", *(["--stat"] if a.stat else []), "--", *paths)
    new = storegit.untracked(root, paths)
    if new:
        print(f"\n{len(new)} untracked (new) file{'s' if len(new) != 1 else ''}:")
        for p in new:
            print(f"  {p}")
    return rc


def _events(argv: list[str]) -> int:
    """`mem events stats`: what the event log holds, and the hook's own cost."""
    import argparse
    import json
    import statistics
    from collections import Counter
    from pathlib import Path

    from claude_hybrid_memory import events
    from claude_hybrid_memory.store import STORE

    ap = argparse.ArgumentParser(prog="mem events")
    ap.add_argument("action", choices=["stats"])
    ap.add_argument("--root", type=Path, default=STORE)
    ap.add_argument(
        "--since",
        metavar="YYYY-MM-DD",
        help="only events from this day on (the last retrospective, say)",
    )
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    evs = [e for e in events.read_all(a.root) if not a.since or str(e.get("ts", "")) >= a.since]
    kinds = Counter(e.get("event") for e in evs)
    tools = Counter(e.get("tool") for e in evs)
    ms = sorted(e["ms"] for e in evs if isinstance(e.get("ms"), (int, float)))
    first = evs[0]["ts"] if evs else None
    out = {
        "events": len(evs),
        "by_kind": dict(kinds),
        "by_tool": dict(tools),
        "git_writes": events.git_writes(a.root, first),
        "first": evs[0]["ts"] if evs else None,
        "last": evs[-1]["ts"] if evs else None,
        "sessions": len({e.get("session") for e in evs}),
        "ms_p50": statistics.median(ms) if ms else None,
        "ms_p95": ms[min(len(ms) - 1, int(len(ms) * 0.95))] if ms else None,
        "top_read": Counter(e.get("path") for e in evs if e.get("event") == "read").most_common(10),
        "verified": [
            {"ts": e.get("ts"), "path": e.get("path"), "note": e.get("note")}
            for e in evs
            if e.get("event") == "verified"
        ],
        "stale_writes": events.stale_writes(a.root, evs),
    }
    if a.json:
        print(json.dumps(out, indent=2))
        return 0
    print(
        f"{out['events']} events ({', '.join(f'{n} {k}' for k, n in kinds.items()) or 'none'}) "
        f"from {out['sessions']} sessions, {out['first']} .. {out['last']}"
    )
    if tools:
        print(f"by tool: {', '.join(f'{n} {k}' for k, n in tools.most_common())}")
    gw = out["git_writes"]
    if gw:
        print(
            f"writes from store git since then: {gw['changes']} file changes, "
            f"{gw['files']} distinct files, in {gw['commits']} commits"
        )
    if ms:
        print(
            f"hook in-process time: p50 {out['ms_p50']:.1f} ms, p95 {out['ms_p95']:.1f} ms "
            "(plus ~10 ms interpreter start, not visible from inside)"
        )
    for path, n in out["top_read"]:
        print(f"  {n:4d}  {path}")
    print(f"checks on use (`mem verified`): {len(out['verified'])}")
    for v in out["verified"]:
        print(f"  {str(v['ts'])[:10]}  {v['path']}: {v['note']}")
    sw = out["stale_writes"]
    print(f"written while past window, no `mem verified` from that session: {len(sw)}")
    for w in sw:
        age = "never verified" if w["age"] is None else f"{w['age']}d > {w['limit']}d"
        later = f"; checked later {', '.join(w['verified_later'])}" if w["verified_later"] else ""
        print(
            f"  {w['first'][:10]}  {w['path']}  ({w['volatility']}, {age}) "
            f"session {w['session'][:8]} in {Path(str(w['cwd'] or '')).name or '?'}{later}"
        )
    return 0


def _cache(argv: list[str]) -> int:
    """`mem index | find | show | history | supersede`: the derived cache."""
    import argparse
    import json
    from pathlib import Path

    from claude_hybrid_memory import cache
    from claude_hybrid_memory.store import STORE

    cmd, rest = argv[0], argv[1:]
    ap = argparse.ArgumentParser(prog=f"mem {cmd}")
    ap.add_argument("--root", type=Path, default=STORE, help=f"store root (default {STORE})")
    ap.add_argument("--json", action="store_true")
    if cmd == "index":
        ap.add_argument("--rebuild", action="store_true", help="drop and rebuild every row")
    elif cmd == "find":
        ap.add_argument(
            "terms",
            nargs="*",
            help="words, matched as prefixes anywhere in a memory; memories with "
            "every word first, else those with the most, labelled partial",
        )
        ap.add_argument("--territory", "-t", help="only this territory and those under it")
        ap.add_argument("--all", action="store_true", help="include archive/")
        ap.add_argument(
            "--superseded", action="store_true", help="include memories a newer one supersedes"
        )
        ap.add_argument("--limit", type=int, default=10)
    elif cmd == "supersede":
        ap.description = (
            "Mark <new> as replacing <old>. Write <new> first with `mem new`: "
            "nothing is carried over from <old>, on purpose. Writes at once: "
            "`supersedes:` into <new>, every live [[old]] link rewritten to "
            "[[new]] (each printed) except in always-loaded gate text (GATES.md, "
            "MACHINE.md, ROUTER.md, standing/, a MEMORY.md GATES section), which "
            "is listed for you to Edit; and <old> dropped from its index. <old> "
            "itself is never edited. Undo with `mem restore`."
        )
        ap.add_argument("old", help="the memory being replaced")
        ap.add_argument("new", help="the memory replacing it; gets the `supersedes:` line")
    elif cmd == "history":
        ap.add_argument("spec", help="slug, territory/slug, or a store-relative path")
    elif cmd == "verified":
        ap.description = (
            "Record that this memory's claim was checked against the world and "
            "HELD: stamps last_verified with today. It means the content is "
            "right, not that you looked. If it drifted, `Edit` the line at the "
            "path `mem show` prints first; if the conclusion flipped, `mem new` "
            "the replacement and `mem supersede` this one."
        )
        ap.add_argument("spec", help="slug, territory/slug, or a store-relative path")
        ap.add_argument(
            "-m",
            "--note",
            required=True,
            help="what was checked against the world, e.g. 'HEAD is 4211e13'",
        )
    elif cmd == "no-split":
        ap.description = (
            "Record that the user declined splitting this oversized memory. Writes "
            '`splittable: "no until N KB: REASON"`, N being the next 10 KB step above '
            "its size now. `mem audit` stops asking until the file grows past N KB, then "
            "asks once more with this reason; run it again to raise the ceiling. "
            "Only on the user's say-so: a split being hard is not a reason."
        )
        ap.add_argument("spec", help="slug, territory/slug, or a store-relative path")
        ap.add_argument(
            "-m",
            "--note",
            required=True,
            help="The user's reason, e.g. 'one continuous argument; splitting loses the thread'",
        )
    else:
        ap.add_argument(
            "spec",
            help="slug, territory/slug, a store-relative path, or a "
            "territory (prints its MEMORY.md)",
        )
        part = ap.add_mutually_exclusive_group()
        part.add_argument("--meta", action="store_true", help="frontmatter and outline")
        part.add_argument(
            "--section", metavar="HEADING", help="one section (exact, else substring)"
        )
        part.add_argument("--full", action="store_true", help="the whole file")
        ap.add_argument("--at", metavar="REV", help="the file as it was at this store commit")
    a = ap.parse_args(rest)
    if not a.root.is_dir():
        print(f"no store at {a.root}", file=sys.stderr)
        return 2

    conn = cache.connect(a.root, fresh=cmd == "index" and a.rebuild)
    st = cache.refresh(conn, a.root)

    if cmd == "index":
        if a.json:
            print(json.dumps(st.__dict__))
        else:
            areas = ", ".join(f"{n} {k}" for k, n in sorted(st.by_area.items()))
            print(
                f"{st.files} files ({areas}), {st.sections} sections in {st.ms:.0f} ms: "
                f"{st.added} added, {st.updated} updated, {st.removed} removed, "
                f"{st.touched} touched, {st.unchanged} unchanged"
            )
        return 0

    if cmd == "find" and not a.terms:
        hint = f"; to read a territory's index, `mem show {a.territory}`" if a.territory else ""
        print(f"mem find: give at least one word{hint}", file=sys.stderr)
        return 2
    if cmd == "find":
        found = cache.find(conn, a.terms, a.territory, a.all, a.superseded, a.limit)
        _log(
            a.root,
            "search",
            a.territory or "",
            "mem find",
            query=a.terms,
            hits=[h.path for h in found.hits],
        )
        if a.json:
            print(
                json.dumps(
                    {
                        "hits": [h.__dict__ for h in found.hits],
                        "archive_hidden": found.archive_hidden,
                        "superseded_hidden": found.superseded_hidden,
                        "partial": found.partial,
                        "elsewhere": found.elsewhere,
                    },
                    indent=2,
                )
            )
            return 0
        words = cache.query_words(a.terms)
        if found.partial:
            print(
                f"No memory has every word ({' '.join(words)}); showing those with the "
                "most, labelled.\n"
            )
        for h in found.hits:
            line = h.sections[0][1] if h.sections else 1
            secs = " · ".join(dict.fromkeys(s for s, _ in h.sections[:2]))
            head = " · ".join(
                x
                for x in (
                    f"{h.path}:{line}",
                    h.status,
                    h.tier,
                    h.last_verified and f"verified {h.last_verified}",
                    h.due,
                    found.partial and f"{h.matched}/{len(words)} words",
                    h.superseded_by and f"SUPERSEDED by {', '.join(h.superseded_by)}",
                    secs and f"§ {secs}",
                )
                if x
            )
            print(head)
            if h.description:
                d = h.description
                print("  " + (d if len(d) <= 220 else d[:217] + "..."))
        if not found.hits:
            print("no matches" + (f" in {a.territory}" if a.territory else ""))
            if found.elsewhere:
                print(
                    f"{found.elsewhere} match{'es' if found.elsewhere != 1 else ''} in other "
                    "territories; drop --territory to see them"
                )
        if found.archive_hidden or found.superseded_hidden:
            print()
        for n, where, flag in (
            (found.archive_hidden, "in archive/", "--all"),
            (found.superseded_hidden, "superseded", "--superseded"),
        ):
            if n:
                print(f"{n} match{'es' if n != 1 else ''} {where} not shown ({flag})")
        return 0

    if cmd == "supersede":
        return _supersede(conn, a.root, a.old, a.new)
    if cmd == "show" and a.at:
        return _show_at(conn, a)
    idx = cmd == "show" and not cache.resolve(conn, a.spec) and _territory_index(a.root, a.spec)
    if idx:
        # ROUTER says "PULL WHEN ..."; this is the pull. A territory's MEMORY.md, whole.
        _log(a.root, "read", idx.relative_to(a.root).as_posix(), "mem show")
        print(f"{idx.parent.relative_to(a.root / 'territories').as_posix()}  {idx}\n")
        print(idx.read_text(encoding="utf-8", errors="replace"), end="")
        return 0
    one = _resolve_one(conn, a.spec)
    if one is None:
        return 2
    path, container, slug = one
    if cmd == "history":
        return _history(conn, a.root, path, a.json)
    if cmd == "verified":
        return _verified(conn, a.root, path, a.note)
    if cmd == "no-split":
        return _no_split(conn, a.root, path, a.note)
    p = a.root / path
    if cmd == "show":
        _log(a.root, "read", path, "mem show")
    fid = conn.execute("SELECT id FROM files WHERE path=?", (path,)).fetchone()[0]
    newer = cache.superseded_by(conn, fid)
    text = p.read_text(encoding="utf-8", errors="replace")
    return _show_text(a, text, p, container, slug, newer, conn)


def _show_text(a, text: str, p, container: str, slug: str, newer: list[str], conn=None) -> int:
    import json

    from claude_hybrid_memory import cache

    if a.full:
        print(text, end="" if text.endswith("\n") else "\n")
        return 0
    if a.section:
        cands, body = cache.section_text(text, a.section)
        if not body:
            msg = "matches several sections" if cands else "matches no section"
            print(f"{a.section!r} {msg} in {container}/{slug}; headings:", file=sys.stderr)
            for s in cands or cache.sections_of(text):
                if s.heading:
                    print(f"  {'#' * s.level} {s.heading}", file=sys.stderr)
            return 2
        print(f"{p}:{cands[0].line}\n\n{body}")
        return 0
    from claude_hybrid_memory.store import parse_frontmatter

    meta, _, _ = parse_frontmatter(text)
    if a.json:
        print(
            json.dumps(
                {
                    "path": str(p),
                    "container": container,
                    "slug": slug,
                    "meta": meta,
                    "superseded_by": newer,
                    "outline": [
                        {"level": s.level, "heading": s.heading, "line": s.line}
                        for s in cache.sections_of(text)
                        if s.heading
                    ],
                },
                default=str,
                indent=2,
            )
        )
        return 0
    print(f"{container}/{slug}  {p}")
    if newer:
        print(f"SUPERSEDED by {', '.join(newer)}; `mem history {slug}` for the chain")
    elif not a.at and not container.startswith("archive"):  # `--at` shows the past, not now
        import datetime as dt

        from claude_hybrid_memory.audit.freshness import past_window

        if due := past_window(meta, dt.date.today()):
            print(
                f"{due.marker()}: check the claim you will rely on, then `Edit` this path "
                "or `mem verified`"
            )
    if a.meta:
        for k, v in meta.items():
            if k == "metadata" and isinstance(v, dict):
                continue  # its keys are hoisted to the top level and print there
            print(f"  {k}: {v}")
        print(f"  ({len(text.encode())} bytes, {text.count(chr(10))} lines)")
        for s in cache.sections_of(text):
            if s.heading:
                print(f"  {'  ' * (s.level - 1)}{s.heading}  :{s.line}")
        if conn is not None and not a.at:
            # "Does anything depend on this?" had to be answered from absence with rg (eval)
            from claude_hybrid_memory import relink

            g = cache.graph(conn)
            node = g.nodes.get(p.relative_to(a.root).as_posix())
            links = relink.backlinks(a.root, list(g.nodes.values()), node) if node else []
            print(f"  linked from ({len(links)}):" if links else "  linked from: nothing")
            for c in links:
                print(f"    {c.path}:{c.line}")
        return 0
    desc = str(meta.get("description") or "").strip()
    if desc:
        print(f"\n{desc}")
    para = cache.opening_paragraph(text)
    if para:
        print(f"\n{para}")
    # Said, not implied: the default view is the description and the opening paragraph,
    # and a 24-line memory showing 5 read as the whole file (eval 2026-11-04).
    _, body, _ = parse_frontmatter(text)
    rest = len([ln for ln in body.strip().split("\n")]) - (para.count("\n") + 1 if para else 0)
    heads = [x.heading for x in cache.sections_of(text) if x.heading]
    if rest > 0:
        outline = f"; sections: {' · '.join(heads[:6])}" if heads else ""
        print(f"\n({rest} more lines: `--full` for all, `--section H` for one{outline})")
    return 0


def _resolve_at(store, rev: str):
    """(store root, commit sha) for `--at REV`, or None after saying why on stderr."""
    import os
    from pathlib import Path

    from claude_hybrid_memory import storegit

    root = Path(os.path.realpath(store))
    if not storegit.is_repo(root):
        print(f"{root} is not a git repository (setup.md step 1b)", file=sys.stderr)
        return None
    sha = storegit.resolve(root, rev)
    if not sha:
        print(f"{rev!r} names no commit in the store", file=sys.stderr)
        return None
    return root, sha


def _show_at(conn, a) -> int:
    """`mem show --at REV`: a memory, or any store file, as that commit had it. The spec
    resolves against today's memories first, then as a store-relative path, so a file
    since deleted or renamed is still reachable by its old path."""
    import os
    from pathlib import Path

    from claude_hybrid_memory import cache, storegit

    at = _resolve_at(a.root, a.at)
    if at is None:
        return 2
    root, sha = at
    rows = cache.resolve(conn, a.spec)
    if len(rows) == 1:
        path, container, slug = rows[0]
    else:
        path = (
            Path(os.path.relpath(os.path.realpath(a.spec), root)).as_posix()
            if os.path.isabs(a.spec)
            else a.spec
        )
        path = storegit.locate(root, sha, path)
        container, slug = os.path.dirname(path).removeprefix("territories/"), Path(path).stem
    data = storegit.read_at(root, sha, path)
    if data is None:
        print(f"{path} did not exist at {a.at}", file=sys.stderr)
        return 2
    return _show_text(
        a, data.decode("utf-8", errors="replace"), f"{a.at}:{path}", container, slug, []
    )


def _log(root, event: str, path: str, tool: str, **extra) -> None:
    """A usage event from `mem` itself. It runs from Bash, which the PostToolUse hook
    skips for `mem` commands, so without this its reads would be invisible."""
    import os

    from claude_hybrid_memory import events

    try:
        events.append(
            root,
            {
                "event": event,
                "path": path,
                "tool": tool,
                "session": os.environ.get("CLAUDE_CODE_SESSION_ID", ""),
                "cwd": os.getcwd(),
                **extra,
            },
        )
    except OSError:
        pass


def _territory_index(root, spec: str):
    """The MEMORY.md a spec names as a territory (`home/unraid`, `territories/home/unraid`,
    or its MEMORY.md path), else None."""
    t = spec.strip("/").removeprefix("territories/").removesuffix("/MEMORY.md")
    p = root / "territories" / t / "MEMORY.md"
    return p if t and p.is_file() else None


def _resolve_one(conn, spec: str):
    """(path, container, slug) for exactly one memory, else say why on stderr."""
    from claude_hybrid_memory import cache

    rows = cache.resolve(conn, spec)
    if len(rows) == 1:
        return rows[0]
    if rows:
        print(f"{spec!r} is ambiguous; name one:", file=sys.stderr)
        for _, container, slug in rows:
            print(f"  {container}/{slug}", file=sys.stderr)
    else:
        print(
            f"no memory or territory {spec!r}; try `mem find {spec}`, or ROUTER.md for "
            "territory names",
            file=sys.stderr,
        )
    return None


def _history(conn, root, path: str, as_json: bool) -> int:
    """`mem history`: the version chain in both directions, then git's log of the file."""
    import json

    from claude_hybrid_memory import cache, chains, storegit

    g = cache.graph(conn)
    info = dict(
        ((p, (st, d)) for p, st, d in conn.execute("SELECT path, status, description FROM files"))
    )
    older, newer = chains.walk(g, path, "older"), chains.walk(g, path, "newer")
    log = storegit.file_log(root, path)

    def row(depth, node, note):
        if node is None:
            return {"depth": depth, "ref": note}
        st, desc = info.get(node.path, ("", ""))
        return {
            "depth": depth,
            "key": node.key,
            "path": node.path,
            "area": node.area,
            "status": st,
            "description": desc,
            "note": note,
        }

    me = g.nodes[path]
    if as_json:
        print(
            json.dumps(
                {
                    "key": me.key,
                    "path": path,
                    "superseded": path in g.superseded(),
                    "older": [row(*x) for x in older],
                    "newer": [row(*x) for x in newer],
                    "commits": [
                        dict(zip(("date", "commit", "subject"), c, strict=False)) for c in log
                    ]
                    if log is not None
                    else None,
                },
                indent=2,
            )
        )
        return 0
    print(f"{me.key}  {root / path}")
    print("  SUPERSEDED" if path in g.superseded() else "  current: nothing supersedes it")

    def show(title, walked, empty):
        print(f"\n{title}")
        if not walked:
            print(f"  {empty}")
        for x in walked:
            r = row(*x)
            pad = "  " * r["depth"]
            if "ref" in r:
                print(f"{pad}{r['ref']}")
                continue
            tags = " · ".join(
                t
                for t in (r["status"], "archive" if r["area"] == "archive" else "", r["note"])
                if t
            )
            print(f"{pad}{r['key']}" + (f"  [{tags}]" if tags else ""))
            if r["description"]:
                d = r["description"]
                print(f"{pad}  {d if len(d) <= 160 else d[:157] + '...'}")

    show("Supersedes (older):", older, "nothing")
    show("Superseded by (newer):", newer, "nothing")
    print("\nCommits touching this file:")
    if log is None:
        print("  (no git history: the store is not a repository, or git failed)")
    for date, commit, subject in log or []:
        print(f"  {date}  {commit}  {subject}")
    if log == []:
        print("  none yet (uncommitted)")
    return 0


def _supersede(conn, root, old_spec: str, new_spec: str) -> int:
    """`mem supersede <old> <new>`: write `supersedes:` into <new>. <old> is never touched.

    Mechanical help only: deciding that <new> replaces <old>, and writing <new>, are the
    session's job."""
    import os

    from claude_hybrid_memory import cache, chains

    old, new = _resolve_one(conn, old_spec), _resolve_one(conn, new_spec)
    if old is None or new is None:
        return 2
    g = cache.graph(conn)
    o, n = g.nodes[old[0]], g.nodes[new[0]]
    if o.path == n.path:
        print("a memory cannot supersede itself", file=sys.stderr)
        return 2
    if n.area == "archive":
        print(f"{n.key} is in archive/; a retired memory supersedes nothing", file=sys.stderr)
        return 2
    if o.path in g.older.get(n.path, []):
        print(f"{n.key} already supersedes {o.key}")
        return 0
    if any(x and x.path == n.path for _, x, _ in chains.walk(g, o.path, "older")):
        print(
            f"refused: {o.key} already supersedes {n.key} (directly or through a chain); "
            "this would make a loop",
            file=sys.stderr,
        )
        return 2
    p = root / n.path
    text = p.read_text(encoding="utf-8")
    if not text.startswith("---") or text.find("\n---", 3) == -1:
        print(f"{p} has no frontmatter to add `supersedes:` to", file=sys.stderr)
        return 2
    unique = len(chains.lookup(list(g.nodes.values()), o.slug, n.container)) == 1
    p.write_text(chains.with_refs(text, [*n.refs, o.slug if unique else o.key]), encoding="utf-8")
    # The PostToolUse hook skips `mem` commands, so this one logs itself.
    _log(root, "write", n.path, "mem supersede")
    cache.refresh(conn, root)
    print(
        f"{n.key} now supersedes {o.key}; {o.key} is unchanged on disk and drops out of "
        "default search"
    )
    others = [s.key for s in g.successors(o.path) if s.path != n.path]
    if others:
        print(f"note: {o.key} is also superseded by {', '.join(others)}")
    from claude_hybrid_memory import relink

    changes = relink.relink(root, list(g.nodes.values()), o, n)
    done = [c for c in changes if not c.protected]
    held = [c for c in changes if c.protected]
    for c in done:
        print(f"relinked {c.path}:{c.line}\n  - {c.before.strip()}\n  + {c.after.strip()}")
    if done:
        _log(root, "write", n.path, "mem supersede", relinked=sorted({c.path for c in done}))
    if held:
        print(
            f"\nNOT rewritten: {len(held)} link(s) in always-loaded gate text, which needs the "
            "user's named go-ahead to edit. Ask, then Edit each line:"
        )
        for c in held:
            print(f"  {root / c.path}:{c.line}\n  - {c.before.strip()}\n  + {c.after.strip()}")
    r = root / "territories" / o.container / "MEMORY.md"
    if o.area == "territory" and r.is_file():
        from claude_hybrid_memory import render

        text = r.read_text(encoding="utf-8", errors="replace")
        if render.markers(text):
            render.render(root, o.container)  # a rendered index drops it itself
        else:
            for line in relink.drop_entry(r, os.path.basename(o.path)):
                print(f"dropped from {r.relative_to(root).as_posix()}: {line}")
    cache.refresh(conn, root)
    return 0


def _verified(conn, root, path: str, note: str) -> int:
    """`mem verified <slug> -m NOTE`: a session checked this memory's claim against the world
    before acting on it, and it held. Stamps `last_verified:` with today and logs a
    `verified` event carrying the note, which the retrospective counts. Like `mem new` it
    never commits: the session-end hook commits the file and the event together.

    A claim that did not hold is not this command's: edit the drift in place and then run
    it, or `mem supersede` when the conclusion flipped."""
    import datetime as dt

    from claude_hybrid_memory import cache, verified
    from claude_hybrid_memory.store import parse_frontmatter

    note = " ".join(note.split())
    if not note:
        print("-m is empty; say what was checked", file=sys.stderr)
        return 2
    g = cache.graph(conn)
    node = g.nodes[path]
    if node.area == "archive":
        print(f"{node.key} is in archive/; nothing acts on a retired memory", file=sys.stderr)
        return 2
    newer = [s.key for s in g.successors(path)]
    if newer:
        print(f"{node.key} is superseded by {', '.join(newer)}; verify that one", file=sys.stderr)
        return 2
    p = root / path
    text = p.read_text(encoding="utf-8")
    meta = parse_frontmatter(text)[0]
    if str(meta.get("tier") or "") == "record":
        print(
            f"{node.key} is a record: dated history, never re-checked. If it is wrong, "
            "write the correction and `mem supersede` it",
            file=sys.stderr,
        )
        return 2
    today = dt.date.today()
    new = verified.stamp(text, today)
    if new is None:
        print(
            f"{p}: frontmatter would not read back with the new date; fix it by hand",
            file=sys.stderr,
        )
        return 2
    was = meta.get("last_verified")
    p.write_text(new, encoding="utf-8")
    _log(root, "verified", path, "mem verified", note=note)
    cache.refresh(conn, root)
    print(f"{node.key}: last_verified {today}" + (f" (was {was})" if was else ""))
    return 0


def _no_split(conn, root, path: str, note: str) -> int:
    """`mem no-split <slug> -m REASON`: the user looked at a split candidate and said it stays
    whole. Writes `splittable: "no until N KB: REASON"` (audit/split.py), logs a
    `no-split` event, and never commits, like `mem verified`. Running it again replaces
    the old reason and ceiling, which is how a file that grew past it is re-declined."""
    import json

    from claude_hybrid_memory import cache
    from claude_hybrid_memory.audit.split import SPLIT_BYTES, field_value, no_split
    from claude_hybrid_memory.render import set_field
    from claude_hybrid_memory.store import parse_frontmatter

    note = " ".join(note.split())
    if not note:
        print("-m is empty; give the user's reason", file=sys.stderr)
        return 2
    g = cache.graph(conn)
    node = g.nodes[path]
    p = root / path
    text = p.read_text(encoding="utf-8")
    meta = parse_frontmatter(text)[0]
    if (
        node.area == "archive"
        or str(meta.get("tier") or "") == "record"
        or list(g.successors(path))
    ):
        print(
            f"{node.key} is archived, superseded or a record; the audit never asks to "
            "split those, so there is nothing to decline",
            file=sys.stderr,
        )
        return 2
    size = len(text.encode())
    if size <= SPLIT_BYTES:
        print(
            f"{node.key} is {size / 1024:.1f} KB, under the {SPLIT_BYTES // 1024} KB the "
            "audit asks about; nothing to decline",
            file=sys.stderr,
        )
        return 2
    value = field_value(size, note)
    try:
        new = set_field(text, "splittable", json.dumps(value, ensure_ascii=False))
    except ValueError:
        new = None
    if new is None or parse_frontmatter(new)[0].get("splittable") != value:
        print(f"{p}: frontmatter would not read back; fix it by hand", file=sys.stderr)
        return 2
    was = no_split(meta)
    p.write_text(new, encoding="utf-8")
    _log(root, "no-split", path, "mem no-split", note=note)
    cache.refresh(conn, root)
    old = f" (was until {was.ceiling_kb} KB)" if was and was.ceiling_kb else ""
    print(f"{node.key}: splittable: {value}{old}")
    return 0


def _run_at(a, argv: list[str]) -> int:
    """`mem audit --at REV`: the same command over the store's tree at REV, exported to a
    temporary directory outside the store. Paths in the report name the live store, so a
    before and after compare line for line."""
    import contextlib
    import io
    import json
    import os
    import tempfile
    from pathlib import Path

    from claude_hybrid_memory import storegit

    if a.command in ("fix", "link", "status"):
        print(
            f"--at is for read-only checks; `mem {a.command}` acts on the live store",
            file=sys.stderr,
        )
        return 2
    at = _resolve_at(a.root, a.at)
    if at is None:
        return 2
    root, sha = at
    with tempfile.TemporaryDirectory(prefix="mem-at-") as tmp:
        tmp = os.path.realpath(tmp)
        storegit.export(root, sha, Path(tmp))
        rest, skip = [], False
        for x in argv:
            if skip:
                skip = False
            elif x in ("--at", "--root"):
                skip = True
            elif not x.startswith(("--at=", "--root=")):
                rest.append(x)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = _run(rest + ["--root", tmp])

    # as printed, and as --json escapes it (Windows backslashes are doubled there)
    def esc(s: str) -> str:
        return json.dumps(s)[1:-1]

    out = buf.getvalue().replace(tmp, str(root)).replace(esc(tmp), esc(str(root)))
    if not a.json:
        out = f"{root} at {a.at} ({sha[:7]})\n" + out
    print(out, end="")
    return rc


def _refine(argv: list[str]) -> int:
    """`mem refine queue`: build the stage 5 queue (fast-adoption §8) and show its head."""
    import argparse
    import json
    from pathlib import Path

    from claude_hybrid_memory.migrate import queue
    from claude_hybrid_memory.store import LEGACY, STORE

    ap = argparse.ArgumentParser(prog="mem refine")
    ap.add_argument("action", choices=["queue"])
    ap.add_argument("--root", type=Path, default=STORE, help=f"store root (default {STORE})")
    ap.add_argument("--legacy", type=Path, default=LEGACY, help="legacy projects dir")
    ap.add_argument("--territory", "-t", help="only items in this territory (or below it)")
    ap.add_argument("--limit", type=int, default=20, help="items to print (default 20)")
    ap.add_argument("--json", action="store_true", help="print the whole queue as JSON")
    a = ap.parse_args(argv)

    q = queue.build(a.root, a.legacy, territory=a.territory)
    f = queue.write(a.root, q)
    if a.json:
        print(json.dumps(q, indent=1, ensure_ascii=False))
        return 0
    items = q["items"]
    by_type: dict[str, int] = {}
    for i in items:
        by_type[i["type"]] = by_type.get(i["type"], 0) + 1
    print(
        f"{len(items)} item(s)"
        + (f" in {a.territory}" if a.territory else "")
        + f", {q['declined']} declined in RETRO.md; written to {f}"
    )
    print("  " + ", ".join(f"{t} {n}" for t, n in sorted(by_type.items(), key=lambda x: -x[1])))
    for n, i in enumerate(items[: a.limit], 1):
        print(f"\n{n:>3}. [{i['type']}] {i['path']}\n     {i['detail'][:200]}")
    if len(items) > a.limit:
        print(f"\n... and {len(items) - a.limit} more (--limit, or --json)")
    return 0


def _move_flags(ap) -> None:
    """The flags every plan-then-apply command shares: mv, mv-territory and archive."""
    from pathlib import Path

    from claude_hybrid_memory.store import LEGACY, STORE

    ap.add_argument("--write", action="store_true", help="apply it (default: show the plan)")
    ap.add_argument("--root", type=Path, default=STORE)
    ap.add_argument("--legacy", type=Path, default=LEGACY)
    ap.add_argument("--json", action="store_true")


def _mv_territory(argv: list[str]) -> int:
    import argparse

    from claude_hybrid_memory import move
    from claude_hybrid_memory.findings import report

    ap = argparse.ArgumentParser(
        prog="mem mv-territory",
        description="Rename a territory or move it to another area: "
        "directory, silo links, router, refs and plan.",
    )
    ap.add_argument("old")
    ap.add_argument("new")
    _move_flags(ap)
    a = ap.parse_args(argv)
    mv = move.plan_territory(a.root, a.legacy, a.old, a.new)
    if isinstance(mv, list):
        return report(mv, a.json)
    if not a.write:
        return report(move.describe(a.root, mv, False), a.json)
    return report(move.apply_territory(a.root, a.legacy, mv), a.json)


def _mv(argv: list[str]) -> int:
    import argparse

    from claude_hybrid_memory import move
    from claude_hybrid_memory.findings import report

    ap = argparse.ArgumentParser(
        prog="mem mv",
        description="Move memories into another territory: the files, "
        "both indexes and `supersedes:` refs.",
    )
    ap.add_argument(
        "memories", nargs="+", metavar="SLUG", help="slug, area/name/slug, or a path to the file"
    )
    ap.add_argument("territory")
    _move_flags(ap)
    a = ap.parse_args(argv)
    fm = move.plan_files(a.root, a.memories, a.territory)
    if isinstance(fm, list):
        return report(fm, a.json)
    if not a.write:
        return report(move.describe_files(a.root, fm, False), a.json)
    return report(move.apply_files(a.root, a.legacy, fm), a.json)


def _archive(argv: list[str]) -> int:
    import argparse

    from claude_hybrid_memory import move
    from claude_hybrid_memory.findings import report

    ap = argparse.ArgumentParser(
        prog="mem archive",
        description="Retire a whole territory, or some memories, to "
        "archive/. Silos linked to a retired territory "
        "are unlinked; relinking is a separate step.",
    )
    ap.add_argument(
        "targets",
        nargs="+",
        metavar="TARGET",
        help="one territory (area/name), or memories (slug, area/name/slug, path)",
    )
    ap.add_argument("--why", required=True, help="the reason, kept in WHY-ARCHIVED.md")
    ap.add_argument("--as", dest="group", help="archive group (default: area-name of the source)")
    _move_flags(ap)
    a = ap.parse_args(argv)
    ar = move.plan_archive(a.root, a.legacy, a.targets, a.why, a.group)
    if isinstance(ar, list):
        return report(ar, a.json)
    if not a.write:
        return report(move.describe_archive(a.root, ar, False), a.json)
    return report(move.apply_archive(a.root, a.legacy, ar), a.json)


# Flags every command takes, and the ones among them that carry a value. A session types
# `mem --root X find ...` as readily as `mem find ... --root X`; every session in the
# 2026-11-04 eval hit `invalid choice` on the first form at least once.
VALUE_FLAGS = {"--root", "--territory", "-t", "--legacy", "--scan", "--dir", "--at"}


def _hoist(args: list[str]) -> list[str]:
    """Move flags given before the subcommand to after it, where its parser reads them."""
    lead, i = [], 0
    while i < len(args) and args[i].startswith("-") and args[i] not in ("-h", "--help"):
        lead.append(args[i])
        i += 1
        if "=" not in lead[-1] and lead[-1] in VALUE_FLAGS and i < len(args):
            lead.append(args[i])
            i += 1
    if not lead or i >= len(args):
        return args
    return [args[i], *args[i + 1 :], *lead]


def main(argv: list[str] | None = None) -> int:
    import time

    t0 = time.perf_counter()
    # Windows writes a pipe in the locale's code page (cp1252), which turns every `·` and
    # `—` into bytes the harness, reading UTF-8, cannot decode. Store files are UTF-8; so is
    # what mem prints, and what a hook reads on stdin.
    if sys.platform == "win32":
        for s in (sys.stdin, sys.stdout, sys.stderr):
            if hasattr(s, "reconfigure"):
                s.reconfigure(encoding="utf-8")
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    args = _hoist(args)
    # The hook path runs at the start of every session, so it is dispatched before argparse
    # or any audit module is imported. tests/test_import_discipline.py holds that line.
    if args[:1] == ["hook"]:
        return _hook(args[1:], t0)
    try:
        if args[:1] and args[0] in CACHE_COMMANDS:
            return _cache(args)
        if args[:1] == ["events"]:
            return _events(args[1:])
        if args[:1] and args[0] in GIT_COMMANDS:
            return _storegit(args)
        if args[:1] == ["render"]:
            return _render(args[1:])
        if args[:1] == ["new"]:
            from claude_hybrid_memory import new

            return new.main(args[1:])
        if args[:1] == ["backfill-verified"]:
            from claude_hybrid_memory import verified

            return verified.backfill_main(args[1:])
        if args[:1] == ["install"]:
            return _install(args[1:])
        if args[:1] == ["migrate"]:
            return _migrate(args[1:])
        if args[:1] == ["refine"]:
            return _refine(args[1:])
        if args[:1] == ["mv-territory"]:
            return _mv_territory(args[1:])
        if args[:1] == ["mv"]:
            return _mv(args[1:])
        if args[:1] == ["archive"]:
            return _archive(args[1:])
        return _run(args)
    except KeyboardInterrupt:
        return 130
