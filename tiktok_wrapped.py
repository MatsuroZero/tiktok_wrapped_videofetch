#!/usr/bin/env python3
"""Usage: python tiktok_wrapped.py user_data_tiktok.json [--limit 20]
Takes the JSON or TXT export. Needs yt-dlp. Safe to stop and rerun."""
import argparse, csv, json, os, random, re, select, socket, subprocess, sys, termios, threading, time, tty
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

VIDEO = re.compile(r"/(?:video|photo)/(\d+)")


def read_export(path, year):
    """Return (section, video_id) for every dated entry in the chosen year."""
    text = Path(path).read_text(encoding="utf-8-sig")
    rows = []

    def add(section, date, link):
        m = VIDEO.search(link)
        if m and (not date or date.startswith(year)):
            rows.append((section, m.group(1)))

    def walk(node, trail):
        if isinstance(node, dict):
            low = {k.lower(): v for k, v in node.items()}
            link = low.get("link") or low.get("videolink")
            if isinstance(link, str):
                add(" > ".join(trail[-2:]), str(low.get("date", "")), link)
            for k, v in node.items():
                walk(v, trail + [k])
        elif isinstance(node, list):
            for item in node:
                walk(item, trail)

    try:
        walk(json.loads(text), [])
    except json.JSONDecodeError:
        date = ""
        for line in text.splitlines():
            if line.lower().startswith("date:"):
                date = line[5:].strip()
            elif VIDEO.search(line):
                add(Path(path).stem, date, line)
    return rows


STOP = threading.Event()
LOCK = threading.Lock()
BLOCK = "IP address is blocked"
PROBE = "7725048544490556690"  # a video known to work
SKIP = {"Log in for access": "login", "Video not available": "unavailable",
        "HTTP Error 404": "unavailable", "post is private": "private",
        "do not have permission": "private"}
WAIT = {"why": "", "until": 0}  # what the status line shows while waiting
BLOCKS = [0]
FORCE = [0]  # pressing c skips block waits until this time
TUNING = Path("tiktok_tuning.json")
MAX_WORKERS = 16  # safety ceiling
STUDY = Path("tiktok_study.json")


def status(info):
    if info.get("creator"):
        return "saved"
    return info.get("skip") or ("login" if info.get("login") else "not fetched")


def best_setting(settings):
    """Fastest setting with 30+ videos, no blocks and at most 10% failures."""
    scores = {}
    for key, r in settings.items():
        n = r["ok"] + r["fail"]
        if n >= 30 and not r["blocks"] and r["fail"] / n <= 0.1 and r["secs"]:
            scores[key] = r["ok"] / r["secs"] * (1 - r["fail"] / n)
    if not scores:
        return None
    workers, pause = max(scores, key=scores.get).split("/")
    return int(workers), float(pause)


DRAWN = [0]  # lines in the live display
SCREEN = threading.Lock()
FILLER = {"fyp", "foryou", "foryoupage", "fy", "viral", "tiktok", "capcut", "xyzbca",
          "trending", "explore", "fypage", "parati", "creatorsearchinsights"}


def to_top():  # back to the first line of the live display
    up = f"\033[{DRAWN[0] - 1}A" if DRAWN[0] > 1 else ""
    return "\r" + up


def say(text):
    with SCREEN:
        print(to_top() + "\033[J" + text, flush=True)
        DRAWN[0] = 0


def draw(status_line, slots, count):
    """Status line plus a grid with one cell per worker, redrawn in place."""
    try:
        width = os.get_terminal_size(sys.stdin.fileno()).columns or 80
    except (OSError, ValueError):
        width = 80
    cols = 4 if width >= 110 else 3
    cell = width // cols
    cells = sorted(set(range(count)) | set(slots.get("busy", [])))
    out = ["\033[K" + status_line]
    for start in range(0, len(cells), cols):
        row = "\033[K"
        for col, i in enumerate(cells[start:start + cols]):
            text = f"👶{i + 1} {slots.get(i, '💤')}"
            row += f"\033[{col * cell + 1}G\033[K{text[:cell - 4]}"
        out.append(row)
    with SCREEN:
        print(to_top() + "\033[?7l" + "\n".join(out) + "\033[J\033[?7h", end="", flush=True)
        DRAWN[0] = len(out)


def hashtags(caption):
    return [t for t in dict.fromkeys(re.findall(r"#(\w+)", caption.lower()))
            if t not in FILLER and not t.startswith("fyp")]


def report(info, seen):
    if not info:
        return "❌ couldn't get one, will retry later"
    if status(info) != "saved":
        return {"login": "🔒 found a locked one", "private": "🙈 found a private one"}.get(
            status(info), "🗑️ that one is gone")
    tags = hashtags(info.get("caption", ""))
    seen.update(tags)
    topic = ", ".join(sorted(tags, key=lambda t: -seen[t])[:2]) or "no tags"
    return f"✅ {topic} @{info['creator']}"


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def online():
    try:
        socket.create_connection(("www.tiktok.com", 443), timeout=10).close()
        return True
    except OSError:
        return False


def pause_for(why, seconds):
    WAIT.update(why=why, until=time.time() + seconds)
    end = WAIT["until"]
    while not STOP.is_set() and FORCE[0] < time.time() < end:
        STOP.wait(min(0.5, max(0, end - time.time())))
    WAIT.update(why="", until=0)


def wait_unblocked():
    """Test PROBE, waiting longer each time. Returns minutes waited."""
    waited, delays = 0, [10, 20, 40, 60]
    while not STOP.is_set():
        if time.time() < FORCE[0]:
            STOP.wait(3)  # don't hammer TikTok while forced
            return waited or 1  # nonzero: never mark the video as gone
        WAIT["why"] = "🔍 testing whether TikTok answers"
        info, error = lookup(PROBE)
        WAIT["why"] = ""
        if info:
            if waited:
                say(f"🟢 Working again after {waited} min")
            return waited
        delay = delays.pop(0) if len(delays) > 1 else delays[0]
        if not waited and online():
            BLOCKS[0] += 1
        say(f"🚫 No answer from TikTok, testing again in {delay} min")
        pause_for("☕ blocked, waiting", delay * 60)
        waited += delay
    return waited


def fetch(vid):
    """Like lookup(), but waits out blocks and internet drops."""
    strikes = 0
    while True:
        info, error = lookup(vid)
        if info or STOP.is_set():
            return info, error
        if BLOCK in error:
            with LOCK:
                waited = wait_unblocked()
            if STOP.is_set():
                return None, "stopped"
            strikes = 0 if waited else strikes + 1
            if strikes >= 2:  # others work, so it's this video
                return {"creator": "", "skip": "unavailable"}, ""
        elif online():
            return info, error
        else:
            say("📡 No internet, waiting...")
            while not online():
                if STOP.is_set():
                    return None, "stopped"
                pause_for("📡 offline, checking again", 15)
            say("🟢 Back online")


def lookup(vid):
    cmd = ["yt-dlp", "--skip-download", "--no-warnings", "--socket-timeout", "20",
           "--print", "%(.{uploader,channel,description})j",
           f"https://www.tiktok.com/@_/video/{vid}"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if r.returncode == 0:
            d = json.loads(r.stdout)
            if d.get("uploader"):
                return {"creator": d["uploader"], "name": d.get("channel") or "",
                        "caption": d.get("description") or ""}, ""
        for text, reason in SKIP.items():  # permanent: don't retry
            if text in r.stderr:
                return {"creator": "", "skip": reason}, ""
        return None, r.stderr.strip()[-200:]  # not cached, retried next run
    except (subprocess.TimeoutExpired, ValueError) as e:
        return None, str(e)[:200]


def read_key():
    """One pressed key, or "" if none. Never blocks."""
    if sys.stdin.isatty() and select.select([sys.stdin], [], [], 0)[0]:
        return os.read(sys.stdin.fileno(), 1).decode(errors="ignore").lower()
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("export")
    ap.add_argument("--year", default="2026")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--workers", type=int, help="fixed count; default tunes itself")
    ap.add_argument("--max-fails", type=int, default=30, help="0 = never stop")
    ap.add_argument("--sample", type=int, help="most watched videos to take from watch history; all other sections kept")
    ap.add_argument("--pause", type=float, help="seconds each worker waits per video")
    ap.add_argument("--only", help="only sections containing this text, e.g. like")
    args = ap.parse_args()

    rows = read_export(args.export, args.year)
    views = Counter(v for s, v in rows if s.startswith("Watch History"))  # before filtering
    if args.only:
        rows = [r for r in rows if args.only.lower() in r[0].lower()]
    if args.sample is not None:
        keep = {v for s, v in rows if not s.startswith("Watch History")}
        watch = sorted({v for s, v in rows if s.startswith("Watch History")} - keep)
        random.Random(1).shuffle(watch)  # random order among equal view counts
        watch.sort(key=lambda v: -views[v])
        keep.update(watch[: args.sample])
        rows = [r for r in rows if r[1] in keep]
    ids = list(dict.fromkeys(v for _, v in rows))
    for name, n in Counter(s for s, _ in rows).most_common():
        print(f"📂 {n:>6}  {name}")
    print(f"🎬 {len(rows)} entries, {len(ids)} unique videos")

    cache_file = Path("tiktok_cache.json")
    cache = json.loads(cache_file.read_text()) if cache_file.exists() else {}
    cache = {k: v for k, v in cache.items() if status(v) != "not fetched"}
    todo = sorted((v for v in ids if v not in cache), key=lambda v: -views[v])[: args.limit]
    total = len(todo)

    tune = {"need": 30, "workers": 8, "pause": 3.0, "blocked_at": MAX_WORKERS + 1}
    TUNING.unlink(missing_ok=True)  # leftover from older versions
    auto = args.workers is None
    study = {"max": None, "levels": {}}
    if STUDY.exists():
        study.update(json.loads(STUDY.read_text()))
    if study["max"]:
        tune["blocked_at"] = study["max"] + 1
        tune["workers"] = min(tune["workers"], study["max"])
        say(f"🔬 Learned limit: {study['max']} workers")
    if args.pause is None:
        tune["pause"] = max(tune["pause"], study.get("min_pause", 0))

    study.setdefault("settings", {})

    def record():  # stats for the setting in use now
        key = f"{tune['workers']}/{tune['pause']:g}"
        return study["settings"].setdefault(key, {"ok": 0, "fail": 0, "secs": 0, "blocks": 0})

    def ease():  # trouble: lengthen the pause and don't go that low again
        if args.pause is None:
            tune["pause"] = min(15, tune["pause"] + 0.5)
            study["min_pause"] = min(3, tune["pause"])
            save(STUDY, study)

    def set_max(level):
        limit = max(1, level - 1)
        if auto and (not study["max"] or limit < study["max"]):
            study["max"] = limit
            tune["blocked_at"] = limit + 1
            ease()
            say(f"🔬 Trouble at {level} workers: maximum set to {limit}")
        save(STUDY, study)
    if not auto:
        tune["workers"] = args.workers
    if args.pause is not None:
        tune["pause"] = args.pause
    if auto and args.pause is None and study.get("done") and best_setting(study["settings"]):
        tune["workers"], tune["pause"] = best_setting(study["settings"])
        say("🏆 Using the best setting found so far")
    say(f"👷 {tune['workers']} workers ({'auto' if auto else 'fixed'}), "
        f"{tune['pause']:g} s pause | 📋 {total} to fetch, {len(ids) - total} not in this run")

    counts = Counter(status(cache[v]) for v in ids if v in cache)
    done = failed = streak = clean = seen_blocks = 0

    def tally():
        return (f"✅ {counts['saved']} | 🔒 {counts['login']} | 🗑️ {counts['unavailable']} | "
                f"🙈 {counts['private']} | ❌ {failed}")

    def paced(vid):
        if STOP.wait(tune["pause"]):
            return None, "stopped"
        return fetch(vid)

    say("Legend: ✅ saved 🔒 login 🗑️ gone 🙈 private ❌ failed")
    pool = ThreadPoolExecutor(max(MAX_WORKERS, tune["workers"]))
    jobs, start, frame = {}, time.time(), 0
    recent = []  # True for each failure among the last 20 videos
    last = time.time()
    seen = Counter(t for v in cache.values() for t in hashtags(v.get("caption", "")))
    slots, slot_of = {}, {}
    old_tty = termios.tcgetattr(sys.stdin) if sys.stdin.isatty() else None
    if old_tty:
        tty.setcbreak(sys.stdin.fileno())  # read keys without Enter
        say("🎮 + / - workers | ] / [ pause | a auto | s stats | c continue now | q quit")
    try:
        while todo or jobs:
            now = time.time()
            if not WAIT["why"]:
                record()["secs"] += now - last
            last = now
            key = read_key()
            if key == "q":
                say("✋ Quitting, progress saved")
                break
            if key == "c":
                FORCE[0] = time.time() + 30
                say("⏩ Forcing continue")
            elif key and key in "+=-[]a":
                auto = key == "a"
                if key in "+=":
                    tune["workers"] = min(MAX_WORKERS, tune["workers"] + 1)
                elif key == "-":
                    tune["workers"] = max(1, tune["workers"] - 1)
                elif key == "]":
                    tune["pause"] = min(15, tune["pause"] + 0.5)
                elif key == "[":
                    tune["pause"] = max(0, tune["pause"] - 0.5)
                clean, recent, streak = 0, [], 0
                say(f"🎮 {'Auto' if auto else 'Manual'}: {tune['workers']} workers, {tune['pause']:g} s pause")
            elif key == "s":
                say("📈 workers/pause | videos | failed | blocks | per hour")
                for name, r in study["settings"].items():
                    if r["ok"] + r["fail"]:
                        say(f"   {name:>8} | {r['ok'] + r['fail']:>5} | {r['fail']:>4} | {r['blocks']:>3} | "
                            f"{r['ok'] / max(r['secs'], 1) * 3600:,.0f}")
            while todo and len(jobs) < tune["workers"] and not WAIT["why"]:
                vid = todo.pop(0)
                job = pool.submit(paced, vid)
                jobs[job] = vid
                used = set(slot_of.values())
                slot_of[job] = next(i for i in range(len(used) + 1) if i not in used)
            finished, _ = wait(jobs, timeout=0.3, return_when=FIRST_COMPLETED)
            for job in finished:
                vid = jobs.pop(job)
                info, error = job.result()
                slots[slot_of.pop(job)] = report(info, seen)
                done += 1
                recent = (recent + [not info])[-20:]
                record()["ok" if info else "fail"] += 1
                if auto:  # study the failure rate at each worker count
                    level = study["levels"].setdefault(str(tune["workers"]), [0, 0])
                    level[0] += 1
                    level[1] += not info
                    if level[0] >= 20 and level[1] / level[0] >= 0.25:
                        set_max(tune["workers"])
                        tune["workers"] = min(tune["workers"], study["max"])
                    if done % 10 == 0:
                        save(STUDY, study)
                if info:
                    cache[vid], streak = info, 0
                    counts[status(info)] += 1
                    clean += 1
                else:
                    streak, failed = streak + 1, failed + 1
                    with open("errors.log", "a", encoding="utf-8") as log:
                        log.write(f"{vid}\t{' '.join(error.split())}\n")
                if done % 10 == 0:
                    save(cache_file, cache)

            if BLOCKS[0] > seen_blocks:  # learn from the block: go gentler
                seen_blocks, clean = BLOCKS[0], 0
                record()["blocks"] += 1
                if auto:
                    set_max(tune["workers"])
                    tune["need"], recent = max(100, tune["need"]), []
                    if tune["workers"] > 1:
                        tune["workers"] -= 1
                    else:
                        tune["pause"] = min(tune["pause"] + 2, 15)
                    say(f"🧠 Slowing down: {tune['workers']} workers, {tune['pause']:g} s pause")
                save(cache_file, cache)
            elif auto and sum(recent) >= 8:  # many failures: slow down
                clean, recent, tune["need"] = 0, [], max(100, tune["need"])
                tune["workers"] = max(1, tune["workers"] - 1)
                ease()
                say(f"🧠 Many failures: {tune['workers']} workers, {tune['pause']:g} s pause")
            elif auto and clean >= tune["need"]:  # clean stretch: try a bit faster
                clean, before = 0, (tune["workers"], tune["pause"])
                if tune["pause"] <= study.get("min_pause", 0):
                    study["done"] = True  # no lower pause left to test
                found = args.pause is None and study.get("done") and best_setting(study["settings"])
                if found:  # all pauses tested: stick with the winner
                    tune["workers"], tune["pause"] = found
                elif args.pause is None:
                    low = study.get("min_pause", 0)
                    tune["pause"] = max(low, tune["pause"] - 0.5)
                if not found and tune["workers"] < min(MAX_WORKERS, tune["blocked_at"] - 1):
                    tune["workers"] += 1
                    tune["need"] += 3  # grows slower than the worker count
                if before != (tune["workers"], tune["pause"]):
                    say(("🏆 Best setting: " if found else "🧠 Going well: ") + f"{tune['workers']} workers, {tune['pause']:g} s pause, "
                        f"next step after {tune['need']}")

            if args.max_fails and streak >= args.max_fails:
                say(f"🛑 {streak} failures in a row, stopping. Last error: {error}")
                break

            frame += 1
            spin = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[frame % 10]
            part = done / total
            bar = "█" * int(part * 15) + "░" * (15 - int(part * 15))
            if WAIT["why"]:
                left = max(0, int(WAIT["until"] - time.time()))
                note = WAIT["why"] + (f" {left // 60}:{left % 60:02d}" if left else "")
            elif done:
                note = f"⏱️ {(time.time() - start) / done * (total - done) / 3600:.1f} h"
            else:
                note = "fetching first videos"
            line = f"{spin} {bar} {part:.1%} {done}/{total} | {tally()} | 👷{len(jobs)}/{tune['workers']} ⏸️{tune['pause']:g}s {'auto' if auto else 'manual'} | {note}"
            slots["busy"] = list(slot_of.values())
            draw(line, slots, tune["workers"])
    except KeyboardInterrupt:
        STOP.set()
        save(cache_file, cache)
        say("✋ Stopping, progress saved")
    finally:
        if old_tty:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old_tty)
    STOP.set()
    save(cache_file, cache)
    pool.shutdown(cancel_futures=True)
    save(STUDY, study)
    say(f"🏁 Total: {tally()}")

    creators, tags = {}, {}
    with open("tiktok_videos.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["video_id", "creator", "name", "caption", "status", "times_watched", "sections"])
        sections = {}
        for section, vid in rows:
            sections.setdefault(vid, {})[section.split(" > ")[0]] = None
            info = cache.get(vid, {})
            if info.get("creator"):
                creators.setdefault(section, Counter())[info["creator"]] += 1
                tags.setdefault(section, Counter()).update(
                    re.findall(r"#(\w+)", info.get("caption", "").lower()))
        for vid in sorted(sections, key=lambda v: (-views[v], v)):
            info = cache.get(vid, {})
            w.writerow([vid, info.get("creator", ""), info.get("name", ""), info.get("caption", ""),
                        status(info), views[vid], "; ".join(sections[vid])])

    for section in creators:
        print(f"\n📊 {section}")
        print("  👤 " + ", ".join(f"{c} ({n})" for c, n in creators[section].most_common(10)))
        print("  #️⃣ " + ", ".join(f"{t} ({n})" for t, n in tags[section].most_common(15)))


if __name__ == "__main__":
    main()