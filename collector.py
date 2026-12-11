# FlipBuy collector: downloads the auction house snapshot that Blizzard
# publishes about once an hour, works out what was bought since the last one,
# and writes a summary for the FlipBuy addon to read after /reload.
#
# Run by the Windows task "FlipBuy collector" every 15 minutes. Most runs find
# that the snapshot has not changed and stop at once.
#
# Files next to this script:
#   blizzard.txt    client_id / client_secret of the Battle.net API key
#   settings.txt    optional: region, ruleset, house, addon_dir (key=value)
#   state.json.gz   the previous snapshot, to compare the next one with
#   stats.json      what was sold, day by day (kept for 30 days)
#   names.json      name, quality and class of every item seen, asked once
#   snapshots\      every snapshot as it was, by day (kept for 90 days)
#   collector.log   what each run did
import base64
import bisect
import collections
import concurrent.futures
import email.utils
import gzip
import json
import os
import sys
import time
import traceback
import urllib.error
import urllib.request

# Where the files live. On the computer: next to this script. In the cloud
# (GitHub Actions) the folder, the key and the output folder come from the environment.
HOME = os.environ.get("FLIPBUY_HOME") or os.path.dirname(os.path.abspath(__file__))
KEEP_DAYS = 30
RATE_DAYS = 7  # "sold per day" is averaged over this many days
# The shortest time a lot can still have left in each class, in hours. A lot
# that vanished sooner than that did not run out: it was bought or taken down.
LEAST_LEFT = {"SHORT": 0, "MEDIUM": 0.5, "LONG": 2, "VERY_LONG": 12}


def path(name):
    return os.path.join(HOME, name)


def read_pairs(name):
    pairs = {}
    try:
        with open(path(name), encoding="utf-8-sig") as f:
            for line in f:
                if "=" in line and not line.lstrip().startswith("#"):
                    key, value = line.strip().split("=", 1)
                    pairs[key.strip()] = value.strip()
    except FileNotFoundError:
        pass
    return pairs


def log(*parts):
    line = time.strftime("%d.%m %H:%M:%S ") + " ".join(str(p) for p in parts)
    try:
        with open(path("collector.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if os.path.getsize(path("collector.log")) > 400_000:  # keep the tail
            with open(path("collector.log"), encoding="utf-8") as f:
                tail = f.readlines()[-1500:]
            with open(path("collector.log"), "w", encoding="utf-8") as f:
                f.writelines(tail)
    except OSError:
        pass
    try:
        print(line)
    except Exception:
        pass


def load_json(name, default, packed=False):
    try:
        opener = gzip.open if packed else open
        with opener(path(name), "rt", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, OSError, ValueError):
        return default


def save_json(name, data, packed=False):
    opener = gzip.open if packed else open
    with opener(path(name + ".new"), "wt", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(path(name + ".new"), path(name))


def get_token(client_id, secret):
    request = urllib.request.Request(
        "https://oauth.battle.net/token", data=b"grant_type=client_credentials",
        headers={"Authorization": "Basic " + base64.b64encode(f"{client_id}:{secret}".encode()).decode()})
    with urllib.request.urlopen(request, timeout=30) as answer:
        return json.load(answer)["access_token"]


def fetch(url, token, known):
    """The snapshot at url, unless it is still the one we already have.
    Returns (data or None, time it was made as text)."""
    headers = {"Authorization": "Bearer " + token, "Accept-Encoding": "gzip"}
    if known:
        headers["If-Modified-Since"] = known
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=180) as answer:
            made = answer.headers.get("last-modified")
            if known and made == known:
                return None, made  # the server ignored the "only if newer" request
            body = answer.read()
            if answer.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            return json.loads(body), made
    except urllib.error.HTTPError as error:
        if error.code == 304:
            return None, known
        raise


def archive(kind, at, lots, settings):
    """Keeps every snapshot as it was, so anything can be worked out again later."""
    if os.environ.get("FLIPBUY_ARCHIVE") == "0":
        return  # in the cloud only the latest snapshot is kept
    try:
        folder = path(os.path.join("snapshots", time.strftime("%Y-%m-%d", time.localtime(at))))
        os.makedirs(folder, exist_ok=True)
        name = os.path.join(folder, time.strftime("%H%M", time.localtime(at)) + f"-{kind}.json.gz")
        with gzip.open(name, "wt", encoding="utf-8") as f:
            json.dump(lots, f, separators=(",", ":"))
        keep = float(settings.get("snapshot_days", 90))
        root = path("snapshots")
        for day in os.listdir(root):
            full = os.path.join(root, day)
            if os.path.isdir(full) and time.time() - os.path.getmtime(full) > keep * 86400:
                for old in os.listdir(full):
                    os.remove(os.path.join(full, old))
                os.rmdir(full)
    except OSError as error:
        log("could not archive the snapshot:", error)


VARIANT = 1000000  # a green item "of the Eagle" is kept as: its variant number * VARIANT + the item's number


def read_lots(data):
    """{lot number: [item, quantity, price of one piece or None, time left]}

    Gear with random properties ("of the Eagle", "of the Monkey"...) comes with
    a variant number; each variant is a different thing with its own price, so
    it is kept as an item of its own."""
    lots = {}
    for lot in data.get("auctions", []):
        quantity = lot.get("quantity", 1) or 1
        price = lot.get("unit_price")
        if price is None and lot.get("buyout"):
            price = lot["buyout"] / quantity
        item = lot["item"]["id"]
        variant = lot["item"].get("bonus_lists")
        if variant:
            item += variant[0] * VARIANT
        lots[str(lot["id"])] = [item, quantity, price, lot.get("time_left", "")]
    return lots


def compare(old, new, hours):
    """What changed between two snapshots, per item: [pieces sold, their value,
    pieces taken down, pieces newly put on sale].

    A lot that vanished before it could run out was bought or taken down by its
    seller. It counts as taken down only when plenty of cheaper lots that were
    there all along are still there: at least as many pieces as the lot itself
    and at least 2% of everything that was on sale. A buyer would have taken
    those first. A few cheap pieces left do not count: they may be the buyer's
    own (a reseller's bait is exactly that), and nobody buys their own lots."""
    left = collections.defaultdict(list)  # item -> [(price, pieces)] of old lots that are still there
    stock = collections.Counter()  # item -> pieces on sale in the old snapshot
    for number, (item, quantity, price, _) in old.items():
        stock[item] += quantity
        if number in new and price is not None:
            left[item].append((price, new[number][1]))
    prices, below = {}, {}
    for item, lots in left.items():
        lots.sort()
        prices[item] = [p for p, _ in lots]
        total, sums = 0, []
        for _, pieces in lots:
            sums.append(total)  # pieces strictly cheaper than this lot (or as cheap and listed before it)
            total += pieces
        sums.append(total)
        below[item] = sums
    gone = collections.defaultdict(lambda: [0, 0, 0, 0])
    for number, (item, quantity, _, _) in new.items():
        if number not in old:
            gone[item][3] += quantity  # put on sale since the last snapshot
    for number, (item, quantity, price, time_left) in old.items():
        now = new.get(number)
        if now:
            if now[1] < quantity and price is not None:  # part of the lot was bought: certain
                gone[item][0] += quantity - now[1]
                gone[item][1] += (quantity - now[1]) * price
            continue
        if price is None or LEAST_LEFT.get(time_left, 0) <= hours:
            continue  # no buyout price, or it may simply have run out
        cheaper = below[item][bisect.bisect_left(prices[item], price)] if item in prices else 0
        if cheaper >= quantity and cheaper * 50 >= stock[item]:
            gone[item][2] += quantity
        else:
            gone[item][0] += quantity
            gone[item][1] += quantity * price
    return gone


def wall_of(levels, share):
    """levels: [(price, pieces)] sorted by price. Returns (wall or None, the
    price half of the stock is cheaper than). Same rule as in the addon."""
    total = sum(q for _, q in levels)
    middle, seen = None, 0
    for price, quantity in levels:
        seen += quantity
        if seen * 2 >= total:
            middle = price
            break
    cap, sane, biggest, piles = (middle or 0) * 3, 0, 0, []
    j, window = 0, 0
    for i, (price, quantity) in enumerate(levels):
        if price > cap:
            break
        sane += quantity
        while j < len(levels) and levels[j][0] <= price * 1.01:
            window += levels[j][1]
            j += 1
        piles.append(window)
        biggest = max(biggest, window)
        window -= quantity
    if biggest * 100 >= sane * share:
        for i, pile in enumerate(piles):
            if pile * 2 >= biggest:
                best = i
                for k in range(i + 1, len(levels)):
                    if levels[k][0] > levels[i][0] * 1.01:
                        break
                    if levels[k][1] > levels[best][1]:
                        best = k
                return levels[best][0], middle
    return None, middle


def lua_number(value):
    if value is None:
        return "nil"
    if abs(value - round(value)) < 0.005:
        return str(int(round(value)))
    return f"{value:.2f}"


def main():
    key = read_pairs("blizzard.txt")
    if os.environ.get("BNET_CLIENT_ID") and os.environ.get("BNET_CLIENT_SECRET"):
        key = {"client_id": os.environ["BNET_CLIENT_ID"], "client_secret": os.environ["BNET_CLIENT_SECRET"]}
    if not key.get("client_id") or not key.get("client_secret"):
        log("no key in blizzard.txt")
        return
    settings = {"region": "eu", "ruleset": "1", "house": "110", "wall_share": "5",
                "addon_dir": r"E:\Games\World of Warcraft\_forever_\Interface\AddOns\OfflineAH"}
    settings.update(read_pairs("settings.txt"))
    if os.environ.get("FLIPBUY_ADDON_DIR"):
        settings["addon_dir"] = os.environ["FLIPBUY_ADDON_DIR"]
    base = (f"https://{settings['region']}.api.blizzard.com/data/wow/ruleset/{settings['ruleset']}"
            f"/auctions/{settings['house']}")
    space = f"?namespace=dynamic-forever-{settings['region']}"

    state = load_json("state.json.gz", {}, packed=True)
    stats = load_json("stats.json", {"sold": {"items": {}, "comm": {}}, "hours": {"items": {}, "comm": {}}})
    token = get_token(key["client_id"], key["client_secret"])

    changed = False
    for kind, address in (("comm", base + "/commodities" + space), ("items", base + space)):
        before = state.get(kind) or {}
        data, made = fetch(address, token, before.get("made"))
        if data is None:
            continue
        lots = read_lots(data)
        at = email.utils.parsedate_to_datetime(made).timestamp() if made else time.time()
        if kind == "items" and state.get("v") != 2:
            before = {}  # kept before variants were told apart: not comparable, start over once
            state["v"] = 2
        if before.get("lots"):
            hours = (at - before["at"]) / 3600
            if 0 < hours <= 12:
                day = str(int(at // 86400))
                gone = compare(before["lots"], lots, hours)
                sold = stats["sold"][kind]
                for item, (pieces, value, taken, listed) in gone.items():
                    if pieces or taken or listed:
                        cell = sold.setdefault(str(item), {}).setdefault(day, [0, 0, 0, 0])
                        if len(cell) < 4:
                            cell.append(0)  # days counted before listings were tracked
                        cell[0] += pieces
                        cell[1] += round(value)
                        cell[2] += taken
                        cell[3] += listed
                stats["hours"][kind][day] = round(stats["hours"][kind].get(day, 0) + hours, 3)
                log(kind, "new snapshot,", len(lots), "lots,", f"{hours:.2f} h since the last one,",
                    sum(g[0] for g in gone.values()), "pieces sold,", sum(g[2] for g in gone.values()), "taken down")
            else:
                log(kind, "new snapshot,", len(lots), "lots, gap of", f"{hours:.1f}", "h is too long to compare")
        else:
            log(kind, "first snapshot,", len(lots), "lots")
        state[kind] = {"made": made, "at": at, "lots": lots}
        changed = True
        archive(kind, at, lots, settings)

    # Forget old days.
    oldest = int(time.time() // 86400) - KEEP_DAYS
    for kind in ("items", "comm"):
        for item in list(stats["sold"][kind]):
            days = stats["sold"][kind][item]
            for day in [d for d in days if int(d) < oldest]:
                del days[day]
            if not days:
                del stats["sold"][kind][item]
        for day in [d for d in stats["hours"][kind] if int(d) < oldest]:
            del stats["hours"][kind][day]
    if changed:
        save_json("state.json.gz", state, packed=True)
        save_json("stats.json", stats)
    names, learned = learn_names(state, token, settings)
    # Nothing new at all: leave the addon's file as it is.
    if changed or learned or not os.path.exists(os.path.join(settings["addon_dir"], "Data.lua")):
        write_addon_file(state, stats, settings, names)


QUALITY = {"POOR": 0, "COMMON": 1, "UNCOMMON": 2, "RARE": 3, "EPIC": 4, "LEGENDARY": 5, "ARTIFACT": 6}


def learn_names(state, token, settings):
    """Name, quality, class, subclass and level of every item on sale. Blizzard
    is asked once per item; the answers are kept in names.json. Items it does
    not know (it has gaps) are remembered as unknown and asked again a week later."""
    names = load_json("names.json", {})
    now = time.time()
    wanted = set()
    for kind in ("comm", "items"):
        for item, _, _, _ in ((state.get(kind) or {}).get("lots") or {}).values():
            item %= VARIANT
            known = names.get(str(item))
            if known is None or (isinstance(known, (int, float)) and now - known > 7 * 86400):
                wanted.add(item)
            elif isinstance(known, list) and len(known) < 9:
                wanted.add(item)  # learned before bag slots and the vendor's price were kept
    if not wanted:
        return names, 0
    base = f"https://{settings['region']}.api.blizzard.com/data/wow/item/"
    tail = f"?namespace=static-forever-{settings['region']}&locale=en_US"

    def ask(item):
        request = urllib.request.Request(base + str(item) + tail, headers={"Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(request, timeout=8) as answer:
                d = json.load(answer)
            return item, [d.get("name"), QUALITY.get((d.get("quality") or {}).get("type"), 1),
                          (d.get("item_class") or {}).get("id"), (d.get("item_subclass") or {}).get("id"),
                          d.get("level") or 0, d.get("required_level") or 0,
                          (d.get("inventory_type") or {}).get("type"),
                          ((d.get("preview_item") or {}).get("container_slots") or {}).get("value") or 0,
                          d.get("sell_price") or 0]
        except urllib.error.HTTPError as error:
            return item, (now if error.code == 404 else None)  # 404: Blizzard does not know this item
        except Exception:
            return item, None  # slow or refused: the next run asks again

    # Blizzard answers these one at a time and sometimes stalls, so a run spends
    # at most a few minutes on it and keeps what it got; the rest comes next time.
    learned = missing = failed = 0
    deadline = time.time() + float(settings.get("names_minutes", 4)) * 60
    queue = sorted(wanted, key=lambda item: (isinstance(names.get(str(item)), list), item))  # new items first
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for start in range(0, len(queue), 200):
            if time.time() > deadline:
                break
            for item, answer in pool.map(ask, queue[start:start + 200]):
                if answer is None or (not isinstance(answer, list) and isinstance(names.get(str(item)), list)):
                    failed += 1  # no answer; what is already known about the item stays
                    continue
                names[str(item)] = answer
                if isinstance(answer, list):
                    learned += 1
                else:
                    missing += 1
            save_json("names.json", names)
            if failed > 60 and failed > learned:
                break  # the service is not answering right now
    log("names:", learned, "learned,", missing, "unknown to Blizzard,", failed, "failed,",
        len(queue) - learned - missing, "left for later")
    return names, learned + missing


def write_addon_file(state, stats, settings, names):
    """One line per item for the addon: where the wall is, the cheapest lot,
    how much is on sale, and how much leaves per day."""
    today = int(time.time() // 86400)
    recent = [str(day) for day in range(today - RATE_DAYS + 1, today + 1)]
    share = float(settings.get("wall_share", 5))
    lines, watched = [], {}
    # The price and the stock of every item, snapshot by snapshot: one line a
    # day for everything, and the last two days hour by hour for goods in stacks.
    daily, hourly, seen = stats.setdefault("daily", {}), stats.setdefault("hourly", {}), stats.setdefault("seen", {})
    added = False
    for kind in ("comm", "items"):
        lots = (state.get(kind) or {}).get("lots") or {}
        hours = sum(stats["hours"][kind].get(day, 0) for day in recent)
        watched[kind] = hours
        show = 12 if kind == "comm" else 8  # cheapest prices listed in full, for the item's own page
        at = (state.get(kind) or {}).get("at") or 0
        fresh = at > seen.get(kind, 0)  # this snapshot is not in the history yet
        day_now = str(int(at // 86400))
        by_item = collections.defaultdict(lambda: collections.Counter())
        for item, quantity, price, _ in lots.values():
            if price is not None:
                by_item[item][round(price)] += quantity
        sold = stats["sold"][kind]
        for item in set(by_item) | {int(i) for i in sold}:
            levels = sorted(by_item.get(item, {}).items())
            wall, _ = wall_of(levels, share) if levels else (None, None)
            pieces = sum(q for _, q in levels)
            days = sold.get(str(item), {})
            gone = sum(days[d][0] for d in recent if d in days)
            value = sum(days[d][1] for d in recent if d in days)
            taken = sum(days[d][2] for d in recent if d in days)
            listed = sum(days[d][3] for d in recent if d in days and len(days[d]) > 3)
            if not levels and not gone:
                continue
            key = str(item)
            if fresh and levels:
                price_now = wall if wall is not None else levels[0][0]
                cell = daily.setdefault(key, {}).get(day_now)
                if cell:
                    cell[0], cell[1], cell[2], cell[3] = price_now, pieces, min(cell[2], price_now), max(cell[3], price_now)
                else:
                    daily[key][day_now] = [price_now, pieces, price_now, price_now]
                if kind == "comm":
                    series = hourly.setdefault(key, [])
                    series.append([int(at), price_now, pieces])
                    del series[:-48]
            fields = []
            about = names.get(str(item % VARIANT))
            if isinstance(about, list) and about[0]:
                fields.append(json.dumps(about[0], ensure_ascii=False))
                fields += [f"ql={about[1]}", f"lv={about[4]}"]
                if len(about) > 5 and about[5]:
                    fields.append(f"rl={about[5]}")  # the level a character needs to use it
                if len(about) > 7 and about[7]:
                    fields.append(f"bs={about[7]}")  # slots, for a bag
                if len(about) > 8 and about[8]:
                    fields.append(f"vp={about[8]}")  # what a vendor pays for it
                if about[2] is not None:
                    fields.append(f"cl={about[2]}")
                if about[3] is not None:
                    fields.append(f"sc={about[3]}")
                slot = about[6] if len(about) > 6 else None
                if slot and slot != "NON_EQUIP" and about[2] in (2, 4):
                    fields.append('sl="' + ("CHEST" if slot == "ROBE" else slot) + '"')
            if item >= VARIANT:
                fields += [f"id={item % VARIANT}", f"b={item // VARIANT}"]
            if levels:
                fields.append("l={" + ",".join(f"{lua_number(p)},{q}" for p, q in levels[:show]) + "}")
            if levels:
                fields += [f"m={lua_number(levels[0][0])}", f"q={pieces}", f"n={len(levels)}"]
            if wall is not None:
                fields.append(f"w={lua_number(wall)}")
            if gone and hours > 0:
                fields += [f"s={lua_number(gone / hours * 24)}", f"v={lua_number(value / gone)}"]
            if taken and hours > 0:
                fields.append(f"c={lua_number(taken / hours * 24)}")
            if listed and hours > 0:
                fields.append(f"a={lua_number(listed / hours * 24)}")
            if kind == "comm":
                fields.append("k=1")
            past = daily.get(key)
            if past:
                fields.append("d={" + ",".join(
                    f"{d},{lua_number(past[d][0])},{past[d][1]},{lua_number((days.get(d) or [0])[0])}"
                    for d in sorted(past, key=int)[-14:]) + "}")
            if hourly.get(key):
                fields.append("h={" + ",".join(f"{t},{lua_number(p)},{q}" for t, p, q in hourly[key][-24:]) + "}")
            lines.append(f"[{item}]={{{','.join(fields)}}},")
        if fresh:
            seen[kind] = at
            added = True
    if added:
        oldest = int(time.time() // 86400) - KEEP_DAYS
        for key in list(daily):
            for day in [d for d in daily[key] if int(d) < oldest]:
                del daily[key][day]
            if not daily[key]:
                del daily[key]
        save_json("stats.json", stats)
    made = {kind: int((state.get(kind) or {}).get("at") or 0) for kind in ("comm", "items")}
    text = (
        "-- Written by the FlipBuy collector (collector.py). Do not edit: it is replaced about once an hour.\n"
        "-- Per item: [1] = name, ql = quality, lv = item level, rl = level needed, bs = bag slots, vp = vendor pays,\n"
        "-- id + b = the real item number and the variant number of gear with random properties (the key is then\n"
        "-- b * 1000000 + id), cl / sc = class and subclass, l = the cheapest\n"
        "-- prices {price, pieces, price, pieces...}, m = cheapest lot, q = pieces on sale, n = different prices,\n"
        "-- w = where the wall starts, s = pieces sold per day, v = their average price, c = pieces taken down\n"
        "-- per day, a = pieces newly put on sale per day, k = sold in stacks, d = by day {day, price, pieces, sold, ...}, h = by snapshot {time, price,\n"
        "-- pieces, ...} (price = the wall, or the cheapest lot where there is no wall).\n"
        "OfflineAHData = {\n"
        f"comm = {made['comm']}, items = {made['items']}, -- when Blizzard made each snapshot (unix time)\n"
        f"hours = {{ comm = {lua_number(watched['comm'])}, items = {lua_number(watched['items'])} }}, "
        f"-- hours watched in the last {RATE_DAYS} days\n"
        "i = {\n" + "\n".join(sorted(lines)) + "\n},\n}\n")
    target = os.path.join(settings["addon_dir"], "Data.lua")
    if not os.path.isdir(settings["addon_dir"]):
        log("addon folder not found:", settings["addon_dir"])
        return
    with open(target + ".new", "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(target + ".new", target)
    log("wrote", target, len(lines), "items")


if __name__ == "__main__":
    # Only one copy at a time: a long first download must not overlap the next scheduled run.
    lock = path("running.lock")
    try:
        if os.path.exists(lock) and time.time() - os.path.getmtime(lock) < 20 * 60:
            sys.exit(0)
        with open(lock, "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    try:
        main()
    except Exception:
        log("FAILED", traceback.format_exc().replace("\n", " | "))
        sys.exit(1)
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass
