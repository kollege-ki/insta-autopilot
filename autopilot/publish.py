"""Postet den nächsten freigegebenen Post aus queue/ – aber nur, wenn gerade
der richtige Zeit-Slot dran ist. Läuft im Workflow alle 30 Minuten.

Slot-Logik:
  explore – die Uhrzeiten aus config.yaml rotieren täglich (sammelt Daten)
  auto    – beste Uhrzeit laut Insights; jeden 5. Tag wird trotzdem rotiert,
            damit sich die Auswertung an Veränderungen anpasst
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from datetime import datetime, time as dtime, timedelta

from .common import (HISTORY_FILE, POSTED, STATE_FILE, gh_warning, load_config, load_json,
                     now, queue_items, save_json)


def parse_slot(s: str) -> dtime:
    h, m = s.split(":")
    return dtime(int(h), int(m))


def slots_for_day(cfg: dict, day) -> tuple[list[str], str]:
    p = cfg["posting"]
    slots = list(p["slots"])
    k = p["posts_per_day"]
    rot = day.toordinal() % len(slots)
    rotated = slots[rot:] + slots[:rot]
    best = load_json(STATE_FILE, {}).get("best_slots") or []
    if p["mode"] == "auto" and best and day.toordinal() % 5 != 0:
        chosen = (best + [s for s in rotated if s not in best])[:k]
        reason = "auto (beste Uhrzeit laut Insights)"
    else:
        chosen = rotated[:k]
        reason = "explore (Uhrzeiten werden getestet)"
    return sorted(chosen), reason


def image_base_url(cfg: dict) -> str:
    base = cfg["instagram"].get("public_base_url", "").strip()
    if base:
        return base.rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY")
    branch = os.environ.get("GITHUB_REF_NAME", "main")
    if not repo:
        raise SystemExit("Keine public_base_url gesetzt und kein GITHUB_REPOSITORY – Bilder-URL unbekannt.")
    return f"https://raw.githubusercontent.com/{repo}/{branch}"


def publish_once(ig, urls: list[str], caption: str) -> tuple[str, str | None]:
    """Postet das Karussell genau einmal. Gibt (media_id, timestamp) zurück; timestamp ist nur
    gesetzt, wenn der Beitrag schon vorher online war und bloß nachgetragen wird.
    Schlägt schon die Prüfung fehl, bricht der Lauf ab – lieber kein Post als ein doppelter."""
    online = ig.find_carousel(caption)
    if online:
        gh_warning(f"Schon online, wird nur nachgetragen: {online.get('permalink', online['id'])}")
        return online["id"], online.get("timestamp")
    try:
        return ig.publish_carousel(urls, caption), None
    except Exception as e:  # noqa: BLE001 – Meta meldet manchmal Fehler, obwohl der Post online ging
        print(f"Fehler beim Veröffentlichen: {e} – prüfe, ob der Post trotzdem online ist", flush=True)
        for _ in range(4):
            time.sleep(15)
            try:
                online = ig.find_carousel(caption)
            except Exception as e2:  # noqa: BLE001
                print(f"Prüfung fehlgeschlagen: {e2}", flush=True)
                continue
            if online:
                gh_warning(f"Meta meldete einen Fehler, der Post ist aber online: {e}")
                return online["id"], None
        raise


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="Sofort posten, Slot-Logik ignorieren")
    ap.add_argument("--dry-run", action="store_true", help="Nur anzeigen, nichts posten")
    ap.add_argument("--reel-nachholen", action="store_true",
                    help="Reel zum letzten Post ohne Reel neu bauen und veröffentlichen (kein neues Karussell)")
    args = ap.parse_args()

    cfg = load_config()
    if args.reel_nachholen:
        return reel_nachholen(cfg, dry_run=args.dry_run)
    tz_now = now(cfg)
    today = tz_now.date()
    history = load_json(HISTORY_FILE, [])
    posted_today = [h for h in history if h["posted_at"][:10] == today.isoformat()]

    slots, reason = slots_for_day(cfg, today)
    print(f"Jetzt {tz_now:%d.%m.%Y %H:%M} · heutige Slots {slots} · Modus {reason} · heute gepostet: {len(posted_today)}")

    slot = None
    if not args.force:
        if len(posted_today) >= cfg["posting"]["posts_per_day"]:
            print("Heute schon fertig gepostet.")
            return
        slot = slots[len(posted_today)]
        if tz_now.time() < parse_slot(slot):
            print(f"Nächster Slot {slot} ist noch nicht erreicht.")
            return
        if history:
            last = datetime.fromisoformat(history[-1]["posted_at"])
            if tz_now - last < timedelta(hours=cfg["posting"]["min_hours_between_posts"]):
                print("Mindestabstand zum letzten Post noch nicht erreicht.")
                return

    items = queue_items()
    if not items:
        gh_warning("Queue ist leer – keine freigegebenen Posts. Workflow 'Content generieren' starten oder PR mergen.")
        return
    if len(items) <= 2:
        gh_warning(f"Nur noch {len(items)} Post(s) in der Queue.")

    item = items[0]
    post = json.loads((item / "post.json").read_text(encoding="utf-8"))
    base = image_base_url(cfg)
    urls = [f"{base}/queue/{item.name}/{img}" for img in post["images"]]
    print(f"→ Poste {item.name} ({len(urls)} Slides)")

    reel_cfg = cfg.get("reels", {})
    reel_file = item / post.get("reel", {}).get("file", "reel.mp4")
    want_reel = reel_cfg.get("enabled") and reel_file.exists()

    if args.dry_run:
        print("Dry-Run – Bild-URLs:\n  " + "\n  ".join(urls))
        print("Reel: " + (f"{reel_file.name} ({post.get('reel', {}).get('seconds', '?')} s)" if want_reel else "keins"))
        print("Caption:\n" + post["caption_final"])
        return

    from .instagram import Instagram  # erst hier, damit Dry-Run ohne Token geht
    ig = Instagram(cfg)
    media_id, online_since = publish_once(ig, urls, post["caption_final"])
    posted_at = tz_now
    if online_since:
        posted_at = datetime.strptime(online_since, "%Y-%m-%dT%H:%M:%S%z").astimezone(tz_now.tzinfo)
        slot = None
    permalink = ig.permalink(media_id)
    print(f"✓ Veröffentlicht: {media_id} {permalink}")

    post["published"] = {"media_id": media_id, "permalink": permalink,
                         "posted_at": posted_at.isoformat(timespec="minutes"), "slot": slot or "manuell"}
    (item / "post.json").write_text(json.dumps(post, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    POSTED.mkdir(exist_ok=True)
    shutil.move(str(item), str(POSTED / item.name))

    entry = {
        "folder": item.name, "title": post["title"], "pillar": post["pillar"], "format": post.get("format", ""),
        "media_id": media_id, "permalink": permalink,
        "posted_at": posted_at.isoformat(timespec="minutes"), "slot": slot or "manuell",
    }
    history.append(entry)
    save_json(HISTORY_FILE, history)

    # Reel zum selben Thema – ein Fehler hier stoppt nichts, das Karussell ist ja schon online
    if want_reel:
        moved = POSTED / item.name
        try:
            reel_id = ig.publish_reel(moved / reel_file.name, post["caption_final"],
                                      share_to_feed=bool(reel_cfg.get("share_to_feed", False)),
                                      thumb_offset_ms=post.get("reel", {}).get("thumb_offset_ms"),
                                      # Fallback: die Datei liegt noch unter queue/ im Repo (öffentlich)
                                      video_url=f"{base}/queue/{item.name}/{reel_file.name}")
            reel_link = ig.permalink(reel_id)
            print(f"✓ Reel veröffentlicht: {reel_id} {reel_link}")
            entry.update(reel_media_id=reel_id, reel_permalink=reel_link)
            post["published"].update(reel_media_id=reel_id, reel_permalink=reel_link)
        except Exception as e:  # noqa: BLE001
            gh_warning(f"Reel nicht veröffentlicht: {e}")
            post["published"]["reel_error"] = str(e)[:300]
        (moved / "post.json").write_text(json.dumps(post, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        save_json(HISTORY_FILE, history)


def reel_nachholen(cfg: dict, dry_run: bool = False) -> None:
    """Baut das Reel zum jüngsten veröffentlichten Post ohne Reel neu und postet nur das Reel."""
    from .reel import build_reel

    history = load_json(HISTORY_FILE, [])
    entry = next((h for h in reversed(history) if not h.get("reel_media_id")), None)
    if not entry:
        print("Alle Posts haben schon ein Reel.")
        return
    folder = POSTED / entry["folder"]
    post = json.loads((folder / "post.json").read_text(encoding="utf-8"))
    info = build_reel(folder, post, cfg)
    if not info:
        raise SystemExit("Reel konnte nicht gebaut werden (ffmpeg?).")
    post["reel"] = info
    print(f"→ Reel für {folder.name} ({info.get('seconds', '?')} s)")
    if dry_run:
        return
    from .instagram import Instagram
    ig = Instagram(cfg)
    reel_cfg = cfg.get("reels", {})
    reel_id = ig.publish_reel(folder / info.get("file", "reel.mp4"), post["caption_final"],
                              share_to_feed=bool(reel_cfg.get("share_to_feed", False)),
                              thumb_offset_ms=info.get("thumb_offset_ms"))
    reel_link = ig.permalink(reel_id)
    print(f"✓ Reel veröffentlicht: {reel_id} {reel_link}")
    entry.update(reel_media_id=reel_id, reel_permalink=reel_link)
    post.setdefault("published", {}).update(reel_media_id=reel_id, reel_permalink=reel_link)
    post["published"].pop("reel_error", None)
    (folder / "post.json").write_text(json.dumps(post, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    save_json(HISTORY_FILE, history)


if __name__ == "__main__":
    main()
