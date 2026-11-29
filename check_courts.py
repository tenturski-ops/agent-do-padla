#!/usr/bin/env python3
"""
Agent do Padla: sprawdza grafik Mana Padel (kluby.org) i wysyła powiadomienie,
gdy na jednym korcie zwolni się ciągły blok o wymaganej długości w zadanym oknie.

Konfiguracja przez zmienne środowiskowe (w GitHub Actions: Variables i Secrets):
  TARGET_DATE      data gry, RRRR-MM-DD                (np. 2026-12-06)
  WINDOW_START     najwcześniejszy początek gry, GG:MM (np. 09:00)
  WINDOW_END       najpóźniejszy koniec gry, GG:MM     (np. 13:00)
  DURATION_MIN     długość gry w minutach, wielokrotność 30 (np. 120)
  COURTS           opcjonalnie: numery kortów 1-8 po przecinku (puste = wszystkie)

Powiadomienia (wystarczy skonfigurować jeden kanał, można kilka):
  WHATSAPP_PHONE + CALLMEBOT_APIKEY   WhatsApp przez CallMeBot
  NTFY_TOPIC                          push przez ntfy.sh (aplikacja ntfy)
  TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID

STATE_FILE (domyślnie state.json) pamięta, o czym już powiadomiono,
żeby nie wysyłać tego samego terminu co 5 minut.
"""
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Warsaw")
CLUB = "mana-padel"
BASE = "https://kluby.org"
SLOT_MIN = 30  # kluby.org pokazuje grafik w półgodzinnych komórkach

# id kortu w kluby.org -> nazwa z grafiku
COURTS = {
    1923: "Kort 1 (Medicover Sport)",
    1924: "Kort 2 (OSHEE)",
    1925: "Kort 3 (BANDERAS)",
    1926: "Kort 4 (CERTINA)",
    1927: "Kort 5 (Dental Fraternity)",
    1928: "Kort 6 (nikalab.)",
    1929: "Kort 7 (CocoNotWater)",
    1930: "Kort 8 (4FLEX)",
}

FREE_LINK = re.compile(rf"/{CLUB}/grafik/rezerwuj/(\d+)/(\d+)")


def env(name, default=None, required=False):
    val = os.environ.get(name, "").strip() or default
    if required and not val:
        sys.exit(f"Brak wymaganej zmiennej {name}")
    return val


def schedule_url(date_str):
    q = urllib.parse.urlencode(
        {"dyscyplina": 4, "data_grafiku": date_str, "typ_obiektu": 0, "strona": 0}
    )
    return f"{BASE}/{CLUB}/grafik?{q}"


def fetch(url):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (agent-do-padla; prywatny monitor 1 terminu)",
            "Accept-Language": "pl-PL,pl;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def parse_free_slots(html):
    """Zwraca {court_id: set(początków wolnych półgodzinnych komórek jako datetime)}."""
    free = {}
    for court, ts in FREE_LINK.findall(html):
        start = datetime.fromtimestamp(int(ts), TZ)
        free.setdefault(int(court), set()).add(start)
    return free


def find_blocks(free, day, win_start, win_end, duration, courts=None):
    """Ciągłe bloki `duration` minut na jednym korcie, mieszczące się w [win_start, win_end]."""
    steps = duration // SLOT_MIN
    first = datetime.combine(day, win_start, TZ)
    last_start = datetime.combine(day, win_end, TZ) - timedelta(minutes=duration)
    found = []
    for court in sorted(free):
        if courts and court not in courts:
            continue
        slots = free[court]
        t = first
        while t <= last_start:
            if all(t + timedelta(minutes=SLOT_MIN * i) in slots for i in range(steps)):
                found.append((court, t, t + timedelta(minutes=duration)))
            t += timedelta(minutes=SLOT_MIN)
    return found


def block_key(court, start, end):
    return f"{court}|{start:%Y-%m-%d %H:%M}|{end:%H:%M}"


def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"notified": []}


def save_state(path, state):
    with open(path, "w") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


# ---------- powiadomienia ----------

def http_get(url):
    with urllib.request.urlopen(url, timeout=30) as r:
        return r.status


def http_post(url, data, headers=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status


def notify(text, link):
    """Wysyła przez wszystkie skonfigurowane kanały; błąd jednego nie blokuje pozostałych."""
    channels = []
    phone, apikey = env("WHATSAPP_PHONE"), env("CALLMEBOT_APIKEY")
    if phone and apikey:
        q = urllib.parse.urlencode({"phone": phone, "text": f"{text}\n{link}", "apikey": apikey})
        channels.append(("WhatsApp", lambda: http_get(f"https://api.callmebot.com/whatsapp.php?{q}")))

    topic = env("NTFY_TOPIC")
    if topic:
        channels.append(("ntfy", lambda: http_post(
            f"https://ntfy.sh/{urllib.parse.quote(topic)}",
            text.encode("utf-8"),
            {"Title": "Wolny kort w Mana Padel!", "Click": link, "Priority": "high", "Tags": "tennis"},
        )))

    token, chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if token and chat:
        data = urllib.parse.urlencode({"chat_id": chat, "text": f"{text}\n{link}"}).encode()
        channels.append(("Telegram", lambda: http_post(
            f"https://api.telegram.org/bot{token}/sendMessage", data)))

    if not channels:
        print("UWAGA: nie skonfigurowano żadnego kanału powiadomień, wypisuję tylko w logu.")
        return []
    sent = []
    for name, send in channels:
        try:
            send()
            sent.append(name)
        except Exception as exc:  # noqa: BLE001
            print(f"Błąd wysyłki przez {name}: {exc}")
    if not sent:
        sys.exit("Żaden kanał nie zadziałał; spróbuję ponownie przy następnym sprawdzeniu.")
    return sent


def main():
    date_str = env("TARGET_DATE", required=True)
    win_start = datetime.strptime(env("WINDOW_START", "09:00"), "%H:%M").time()
    win_end = datetime.strptime(env("WINDOW_END", "13:00"), "%H:%M").time()
    duration = int(env("DURATION_MIN", "120"))
    if duration % SLOT_MIN:
        sys.exit("DURATION_MIN musi być wielokrotnością 30")
    court_nums = [int(c) for c in env("COURTS", "").replace(" ", "").split(",") if c]
    courts = {1922 + n for n in court_nums} or None
    state_path = env("STATE_FILE", "state.json")

    day = datetime.strptime(date_str, "%Y-%m-%d").date()
    now = datetime.now(TZ)
    if datetime.combine(day, win_end, TZ) < now:
        print(f"Termin {date_str} już minął, nic do sprawdzania.")
        return

    url = schedule_url(date_str)
    html = fetch(url) if not env("HTML_FILE") else open(env("HTML_FILE"), encoding="utf-8").read()
    if "grafik" not in html:
        sys.exit("Nieoczekiwana odpowiedź kluby.org (zmiana strony lub blokada).")

    free = parse_free_slots(html)
    blocks = find_blocks(free, day, win_start, win_end, duration, courts)
    print(f"{now:%Y-%m-%d %H:%M} | {date_str} {win_start:%H:%M}-{win_end:%H:%M}, "
          f"{duration} min | wolnych komórek: {sum(map(len, free.values()))} | pasujących bloków: {len(blocks)}")

    state = load_state(state_path)
    already = set(state.get("notified", []))
    current = {block_key(*b) for b in blocks}
    new = [b for b in blocks if block_key(*b) not in already]

    if new:
        lines = [f"• {COURTS.get(c, f'kort {c}')}: {s:%H:%M}–{e:%H:%M}" for c, s, e in new]
        text = (f"🎾 Zwolnił się kort w Mana Padel ({day:%d.%m}):\n" + "\n".join(lines)
                + "\nRezerwuj szybko:")
        print(text)
        print("Wysłano:", notify(text, url) or "-")

    # pamiętamy tylko bloki nadal wolne: jeśli ktoś je zajmie i znów zwolni, dostaniesz kolejne powiadomienie
    state["notified"] = sorted(current)
    state["last_check"] = now.isoformat(timespec="seconds")
    save_state(state_path, state)


if __name__ == "__main__":
    main()
