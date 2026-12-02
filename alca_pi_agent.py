#!/usr/bin/env python3
"""
AL-CA ERP Raspberry Pi GPIO agent.

Default wiring:
- Physical pin 11 = GPIO17/BCM17 signal input. The machine/button must provide 3.3V pulses here.
- Physical pin 9 = GND/Terra. Without an optocoupler, machine ground and Raspberry Pi
  ground must be common (an optocoupler isolates them; then no common ground is needed).

Never feed 5V, 12V, 24V, or noisy industrial voltage directly into a Raspberry Pi GPIO pin.
Use an optocoupler, relay interface, or level shifter when the machine signal is not clean 3.3V logic.
Wiring checklist and measurement-based tuning: README.md.

Çok girişli cihaz: girişler (pin, mod, süzgeç ayarı) CRM'de tanımlanır ve ajan
onları sunucudan alır (``/api/production/pi/config/``); her giriş aynı süreçte
kendi okuyucusuyla okunur ve kayıt ``input`` koduyla gider. CRM'de giriş yoksa
(ya da sunucu bu adresi bilmiyorsa) ajan eskisi gibi tek pinle çalışır
(ALCA_GPIO_BCM). README "Çok girişli (çok portlu) cihaz".
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import queue
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, NamedTuple

# Ajan sürümü. Her kayıtta İKİ ayrı alan olarak gider:
# - measured_by_version: vuruşu ÖLÇEN ajanın sürümü; ölçüm anında kuyruğa yazılır.
# - agent_version: kaydı GÖNDEREN ajanın sürümü; her gönderimde eklenir.
# Pi internetsizken eski ajanın kuyruğa biriktirdiği kayıt güncellemeden sonra
# yeni ajanla gider: agent_version yeni sürümü, measured_by_version ise boş
# (null) gösterir; yani ölçüm bu alanı bilmeyen, 2026.09.30 öncesi bir ajandan
# kalmıştır. İki alan da yoksa kaydı eski ajan göndermiştir. Daha eski dönem
# kaydın şeklinden okunur, ama önce counter.mode'a bakılır (her sürüm yazar):
# 'pulse' alanının yokluğu YALNIZ counter.mode == 'pulse' kayıtta 391b844 öncesi
# (when_pressed) ajan demektir; süre kaydında 'pulse' alanı hiçbir sürümde
# olmaz. Karar sırası: README "Kaydı hangi ajan ölçtü?". Davranışı
# değiştiren her değişiklikte artırılır (biçim: YIL.AY.GÜN, aynı gün ikinci
# sürüm için .2).
AGENT_VERSION = "2026.12.02"

try:
    import requests
except ImportError as exc:  # pragma: no cover
    raise SystemExit("python3-requests is required. Run: sudo apt install python3-requests") from exc

try:
    from gpiozero import DigitalInputDevice
except ImportError as exc:  # pragma: no cover
    raise SystemExit("python3-gpiozero is required. Run: sudo apt install python3-gpiozero") from exc


# GERİYE DÖNÜK UYUMLULUK: ürünün eski adı. Sahadaki Pi'ler bu adla kuruldu
# (env anahtarları, env dosyası, kuyruk klasörü). install.sh onları tek seferde
# yeni ada taşır; ajan yine de eski ayar ve eski yollarla TEK BAŞINA çalışır:
# elle kopyalanırsa ya da geçiş yarım kalırsa üretim sayımı durmamalı.
YENI_ONEK = "ALCA_"
ESKI_ONEK = "UDAR_"
KUYRUK_DOSYASI = "/var/lib/alca-pi-agent/machine_events.sqlite3"
ESKI_KUYRUK_DOSYASI = "/var/lib/udar-pi-agent/machine_events.sqlite3"


def ayar_degeri(kaynak: Mapping[str, str], name: str) -> tuple[str, str]:
    """Ayarı ``kaynak``tan okur: (değerin okunduğu anahtar, değer). TEK YARDIMCI.

    Önce yeni ad (``ALCA_X``), o yoksa ya da boşsa eski ad (``UDAR_X``). İkisi de
    doluysa yeni ad kazanır. Boş değer anahtar hiç yokmuş gibidir (bkz. ``env``).
    Ajan ortam değişkenlerini, diagnose_gpio.py ayar dosyasını bununla okur.
    """
    value = kaynak.get(name, "").strip()
    if value or not name.startswith(YENI_ONEK):
        return name, value
    eski = ESKI_ONEK + name[len(YENI_ONEK):]
    eski_value = kaynak.get(eski, "").strip()
    return (eski, eski_value) if eski_value else (name, "")


def env(name: str, default: str = "") -> str:
    """Ortam değişkenini okur; BOŞ değer, anahtar hiç yokmuş gibi öndeğere düşer.

    ``os.environ.get(name, default)`` anahtar varsa ama değeri boşsa öndeğeri
    değil ``""`` döndürür. Env dosyasında ``ALCA_POLL_INTERVAL_SECONDS=`` gibi
    boş bırakılmış bir satır, sayısal alanlarda ``float("")`` ile ajanı AÇILIŞTA
    çökertiyordu; ``ALCA_QUEUE_DB=`` boş kalınca kuyruk dosyası çalışma dizinine
    düşüyordu. Boş bırakılmış bir ayar "ayarlanmamış" demektir. Eski önekli
    anahtar da okunur (bkz. ``ayar_degeri``).
    """
    return ayar_degeri(os.environ, name)[1] or default


def yeni_yoksa_eski(yeni: str, eski: str) -> str:
    """Yeni yolu verir; yalnız yeni yol yokken eski yol duruyorsa eskisini."""
    return eski if not os.path.exists(yeni) and os.path.exists(eski) else yeni


ENV_DOSYASI = yeni_yoksa_eski("/etc/alca-pi-agent.env", "/etc/udar-pi-agent.env")


def _sayi_hatasi(name: str, value: str, beklenen: str) -> SystemExit:
    return SystemExit(
        f"AYAR HATASI: {ENV_DOSYASI} icinde {name} {beklenen} olmali, su an: {value!r}\n"
        f"Duzeltmek icin Pi'nin terminalinde:  cd ~/alca-pi-agent && bash install.sh --configure\n"
        f"ya da elle:  sudo nano {ENV_DOSYASI}"
    )


def float_env(name: str, default: str) -> float:
    """Sayi ayari. Bozuk deger TRACEBACK ile degil, ne yapilacagini soyleyen mesajla durur."""
    anahtar, value = ayar_degeri(os.environ, name)
    value = value or default
    try:
        return float(value)
    except ValueError:
        raise _sayi_hatasi(anahtar, value, "sayi (ornek: " + default + ")") from None


def int_env(name: str, default: str) -> int:
    anahtar, value = ayar_degeri(os.environ, name)
    value = value or default
    try:
        return int(value)
    except ValueError:
        raise _sayi_hatasi(anahtar, value, "tam sayi (ornek: " + default + ")") from None


def bool_env(name: str, default: str = "false") -> bool:
    return env(name, default).lower() in {"1", "true", "yes", "on"}


# Vuruş süzgecinin öndeğerleri ürün tarafsızdır; makineye göre ayar ÖLÇÜLEREK
# yapılır (diagnose_gpio.py, README "Ayarı ölçerek bulmak"). Öndeğer değişirse
# sahadaki her kurulumun sayımı değişir.
DEFAULT_PULSE_MIN_INTERVAL_SECONDS = 0.20
# En kısa gerçek çevrimi bundan kısa makinede tek tek vuruş saymak hataya
# açıktır (öndeğer süzgeçle kabul edilen en kısa çevrim ~0,22 sn).
FAST_CYCLE_SECONDS = 0.25


def min_interval_suggestion(shortest_cycle_seconds: float) -> float:
    """``ALCA_PULSE_MIN_INTERVAL_SECONDS`` önerisi: en kısa GERÇEK çevrimin yarısı.

    Yarısı 0,01'e aşağı yuvarlanır. Yarısı öndeğerin (0,20) altına düşüyorsa ve
    çevrim ``FAST_CYCLE_SECONDS``'tan uzunsa öndeğer kalır: süzgeç zaten ~0,22
    sn'nin altındaki çevrimi kabul etmez, daha düşük değer bir şey kazandırmaz.
    Çevrim bundan da kısaysa yarısı döner (öneri çevrimi asla aşmaz; aşarsa
    gerçek vuruşlar sayılmazdı). Çevrim bilinmiyorsa (0) öndeğer döner.

    install.sh aynı kuralı awk ile uygular (ARALIK_ONERISI_AWK); test ikisini
    karşılaştırır — biri değişirse öbürü de değişmeli.
    """
    if not shortest_cycle_seconds or shortest_cycle_seconds <= 0:
        return DEFAULT_PULSE_MIN_INTERVAL_SECONDS
    half = math.floor(round(shortest_cycle_seconds * 100 / 2, 6)) / 100
    if half < DEFAULT_PULSE_MIN_INTERVAL_SECONDS and shortest_cycle_seconds > FAST_CYCLE_SECONDS:
        return DEFAULT_PULSE_MIN_INTERVAL_SECONDS
    return half


def pulse_active_level(edge: str) -> bool:
    """Vuruş modunda 'aktif' sayılan pin seviyesi (True = 1).

    rising: boşta 0, vuruşta 1. falling: boşta 1, vuruşta 0.
    both: ESKİ bir ayar ve rising ile AYNI çalışır. Belge bir dönem "her 0/1
    değişimini say" diyordu, ama kod hiçbir zaman öyle saymadı: her zaman tam
    bir boş -> aktif -> boş çevrimini 1 adet saydı. Kod belgeye uydurulsaydı
    sahada 'both' ayarlı cihazlar bir güncellemeyle sessizce ÇİFT saymaya
    başlardı (bir çevrimde iki değişim var). Davranış korundu, belge
    düzeltildi; kurulum sihirbazı artık 'both' önermiyor.
    """
    return edge != "falling"


def seviye_uyarisi(
    pull_up: bool, active_level: bool, mode: str = "pulse", initial: bool | None = None
) -> str | None:
    """pull_up açıkken aktif seviye 0 (falling / low) seçilmişse uyarı metni, değilse None.

    YALNIZ uyarır; okumayı değiştirmez. gpiozero ``DigitalInputDevice(pin,
    pull_up=True)`` seviyeyi kendiliğinden TERS verir (active_state=False):
    pin GND'deyken (kontak kapalı) ``value`` 1, kontak açıkken (iç direnç pini
    3,3 V'a çeker) 0. Ajan ve diagnose_gpio.py ``value``'yu okur; yani
    ``pulse_edge`` / ``duration_active_level`` FİZİKSEL seviyeyi değil ajanın
    okuduğu değeri anlatır. Kontak pin ile GND arasındaysa:
    - NO (normalde açık, işte kapanan) kontak: doğrusu rising / high.
      falling'de işler ARASINDAKİ boşluk 'aktif' sayılır, boşluk
      pulse_max_active_seconds'tan uzunsa vuruş 'takılı sinyal' diye düşer;
      low makinenin DURDUĞU süreyi ölçer.
    - NC (normalde kapalı, işte açılan) kontak: falling / low DOĞRUDUR
      (boşta 1, işte 0 okunur). Vakum-1 26.11.2026'dan beri böyle sayar.
    Kontak tipini ajan bilemez; bu yüzden uyarı yalnız KANITLA yazılır:
    ``initial`` verilmişse yalnız pin o an aktif seviyede (0) okunuyorsa
    (boşta 1 okunan NC kurulum uyarı görmez); ajan ayrıca ilk 'aktif çok uzun'
    düşüşünde yazar.

    Okuma bilerek fiziksel seviyeye çevrilmedi (26.11.2026): sahada
    pull_up=true ile çalışan kurulumların sayımı bir güncellemeyle sessizce
    terslenirdi. Belge, kurulum sihirbazı, diagnose_gpio.py ve CRM ipuçları
    düzeltildi.
    """
    if not pull_up or active_level:
        return None
    if initial is not None and bool(initial) != active_level:
        return None  # boşta 1 okunuyor: NC kontakla tutarlı
    if mode == "duration":
        ayar, no_dogrusu, etki = "duration_active_level=low", "high", "makinenin DURDUGU sure calisma sayilir"
    else:
        ayar, no_dogrusu, etki = (
            "pulse_edge=falling",
            "rising",
            "isler ARASINDAKI bosluk vurus sanilir, bosluk max_active'ten uzunsa vurus 'takili sinyal' diye duser",
        )
    metin = (
        f"UYARI: pull_up=true ile {ayar}. Pull-up acikken ajan seviyeyi TERS okur: kontak kapali (pin GND'de) = 1, "
        f"acik = 0. Bu ayar yalniz NC (normalde kapali) kontakta dogrudur; NO (normalde acik) kontakta dogrusu "
        f"{no_dogrusu}, yoksa {etki}."
    )
    if initial is not None:
        metin += " Pin su an 0 (aktif) okunuyor: makine bostaysa kontak NO'dur."
    return metin + " README 'Pull-up ve okunan seviye'."


@dataclass(frozen=True)
class Config:
    crm_url: str
    device_token: str
    gpio_bcm: int = 17
    pull_up: bool = False
    timeout: float = 5.0
    queue_db: Path = Path(KUYRUK_DOSYASI)
    measurement_mode: str = "pulse"
    pulse_edge: str = "rising"
    poll_interval_seconds: float = 0.002
    pulse_min_active_seconds: float = 0.02
    pulse_rearm_seconds: float = 0.20
    pulse_max_active_seconds: float = 10.0
    pulse_min_interval_seconds: float = DEFAULT_PULSE_MIN_INTERVAL_SECONDS
    # KISA TİTREŞİM YAKALAMA (27.11.2026): 0 = kapalı (okuma eskisi gibi yalnız
    # yoklamayla). > 0 ise pinin aktif kenarı KESMEYLE (gpiozero geri çağrısı)
    # yakalanır ve aktif seviye bu kadar saniye uzatılır: yoklama aralığından
    # kısa (alt-milisaniye) röle titreşimi kaçmaz. Ardışık titreşimleri tek işe
    # toplayan pulse_rearm_seconds'tır (titreşimler arası boşluk ondan kısaysa
    # aynı iş). Bkz. KenarYakalayici.
    pulse_capture_seconds: float = 0.0
    # EN KISA İŞ (02.12.2026): kesintiler rearm ile birleştikten sonra aktifliği
    # bundan kısa kalan çevrim sayılmaz (reason=too_short). 0 = kapalı. Saha:
    # kilit açma makinesinde işten bağımsız 0,1 sn'lik tek sinyaller (başlatma /
    # sıkıştırma) günlük sayımın üçte birini kapı diye sayıyordu; gerçek iş 26-36 sn.
    pulse_min_cycle_seconds: float = 0.0
    duration_unit: str = "seconds"
    min_duration_seconds: float = 0.2
    duration_start_stable_seconds: float = 0.20
    duration_stop_stable_seconds: float = 0.20
    duration_dropout_grace_seconds: float = 1.50
    duration_dropout_log_interval_seconds: float = 30.0
    duration_active_level: str = "high"
    daily_reset: bool = True
    line_id: str = ""
    station_code: str = ""
    operator_id: str = ""
    note: str = "GPIO event"
    send_retry_base_seconds: float = 5.0
    send_retry_validation_seconds: float = 60.0
    send_retry_max_seconds: float = 300.0
    # Giriş düzeni (çok girişli cihaz) CRM'den bu aralıkla yeniden sorulur.
    # 0 ya da eksi: yalnız açılışta. En az CONFIG_REFRESH_MIN_SECONDS.
    config_refresh_seconds: float = 300.0

    @property
    def endpoint(self) -> str:
        return f"{self.crm_url.rstrip('/')}/api/production/pi/events/"

    @property
    def config_endpoint(self) -> str:
        return f"{self.crm_url.rstrip('/')}/api/production/pi/config/"


def load_config() -> Config:
    crm_url = env("ALCA_CRM_URL")
    token = env("ALCA_DEVICE_TOKEN")
    if not crm_url or not token:
        raise SystemExit(f"ALCA_CRM_URL and ALCA_DEVICE_TOKEN are required in {ENV_DOSYASI}")
    mode = env("ALCA_MEASUREMENT_MODE", "pulse").lower()
    if mode not in {"pulse", "duration"}:
        raise SystemExit("ALCA_MEASUREMENT_MODE must be pulse or duration")
    pulse_edge = env("ALCA_PULSE_EDGE", "rising").lower()
    if pulse_edge not in {"rising", "falling", "both"}:
        raise SystemExit("ALCA_PULSE_EDGE must be rising, falling, or both")
    unit = env("ALCA_DURATION_UNIT", "seconds").lower()
    if unit not in {"seconds", "minutes"}:
        raise SystemExit("ALCA_DURATION_UNIT must be seconds or minutes")
    duration_active_level = env("ALCA_DURATION_ACTIVE_LEVEL", "high").lower()
    if duration_active_level not in {"high", "low"}:
        raise SystemExit("ALCA_DURATION_ACTIVE_LEVEL must be high or low")
    return Config(
        crm_url=crm_url,
        device_token=token,
        gpio_bcm=int_env("ALCA_GPIO_BCM", "17"),
        # ALCA_BOUNCE_SECONDS BİLEREK okunmaz. Temmuz 2026'dan (391b844) beri
        # kullanılmıyor: daha eski ajanda gpiozero Button'ın bounce_time'ıydı;
        # 391b844 sayımı PulseCycleDetector'a taşıyınca değer yalnız okunur
        # oldu, pine hiç verilmedi. Bozuk değeri ise ajanı açılışta
        # çökertiyordu (21 Eylül). Süzgeç ALCA_PULSE_* ayarlarıdır. Eski
        # dosyada kalmışsa main() hatırlatır.
        pull_up=bool_env("ALCA_PULL_UP"),
        timeout=float_env("ALCA_HTTP_TIMEOUT", "5"),
        # Yol verilmişse (eski anahtarla bile) ona saygı duyulur; verilmemişse
        # gönderilmemiş kayıtları tutan eski kuyruk yeni klasör yokken kullanılır.
        queue_db=Path(env("ALCA_QUEUE_DB", yeni_yoksa_eski(KUYRUK_DOSYASI, ESKI_KUYRUK_DOSYASI))),
        measurement_mode=mode,
        pulse_edge=pulse_edge,
        poll_interval_seconds=float_env("ALCA_POLL_INTERVAL_SECONDS", "0.002"),
        pulse_min_active_seconds=float_env("ALCA_PULSE_MIN_ACTIVE_SECONDS", "0.02"),
        pulse_rearm_seconds=float_env("ALCA_PULSE_REARM_SECONDS", "0.20"),
        pulse_max_active_seconds=float_env("ALCA_PULSE_MAX_ACTIVE_SECONDS", "10.0"),
        pulse_min_interval_seconds=float_env("ALCA_PULSE_MIN_INTERVAL_SECONDS", "0.20"),
        pulse_capture_seconds=float_env("ALCA_PULSE_CAPTURE_SECONDS", "0"),
        pulse_min_cycle_seconds=float_env("ALCA_PULSE_MIN_CYCLE_SECONDS", "0"),
        duration_unit=unit,
        min_duration_seconds=float_env("ALCA_MIN_DURATION_SECONDS", "0.2"),
        duration_start_stable_seconds=float_env("ALCA_DURATION_START_STABLE_SECONDS", "0.20"),
        duration_stop_stable_seconds=float_env("ALCA_DURATION_STOP_STABLE_SECONDS", "0.20"),
        duration_dropout_grace_seconds=float_env("ALCA_DURATION_DROPOUT_GRACE_SECONDS", "1.50"),
        duration_dropout_log_interval_seconds=float(
            env("ALCA_DURATION_DROPOUT_LOG_INTERVAL_SECONDS", "30.0")
        ),
        duration_active_level=duration_active_level,
        daily_reset=bool_env("ALCA_DAILY_RESET", "true"),
        line_id=env("ALCA_LINE_ID"),
        station_code=env("ALCA_STATION_CODE"),
        operator_id=env("ALCA_OPERATOR_ID"),
        note=env("ALCA_NOTE", "GPIO event"),
        send_retry_base_seconds=float_env("ALCA_SEND_RETRY_BASE_SECONDS", "5"),
        send_retry_validation_seconds=float_env("ALCA_SEND_RETRY_VALIDATION_SECONDS", "60"),
        send_retry_max_seconds=float_env("ALCA_SEND_RETRY_MAX_SECONDS", "300"),
        config_refresh_seconds=float_env("ALCA_CONFIG_REFRESH_SECONDS", "300"),
    )


GPIO_TO_PHYSICAL_PIN = {
    2: 3,
    3: 5,
    4: 7,
    17: 11,
    27: 13,
    22: 15,
    10: 19,
    9: 21,
    11: 23,
    0: 27,
    5: 29,
    6: 31,
    13: 33,
    19: 35,
    26: 37,
    14: 8,
    15: 10,
    18: 12,
    23: 16,
    24: 18,
    25: 22,
    8: 24,
    7: 26,
    1: 28,
    12: 32,
    16: 36,
    20: 38,
    21: 40,
}


def lock_path_for(queue_db: Path) -> Path:
    return queue_db.with_name(queue_db.name + ".lock")


def acquire_single_instance_lock(queue_db: Path):
    """Aynı Pi'de ikinci bir ajanın çalışmasını engeller.

    İki ajan aynı pini okuyup aynı tokenla gönderirse her vuruş iki kez sayılır
    (eski kurulumdan kalma ikinci servis, elle başlatılmış deneme). Kilit
    dosyası kuyruk DB'sinin yanındadır: aynı kuyruğu kullanan iki süreç de
    böylece dışlanır. Kilit çekirdekte tutulur: ajan çökse ya da öldürülse bile
    kendiliğinden bırakılır, dosyayı silmek gerekmez. Dönen dosya nesnesi süreç
    boyunca açık tutulmalıdır; kapanırsa kilit bırakılır.
    """
    path = lock_path_for(queue_db)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.seek(0)
        owner = handle.read().strip()
        handle.close()
        raise SystemExit(
            f"AJAN ZATEN CALISIYOR: {path} kilidi baska bir surecte"
            + (f" (pid {owner})" if owner else "")
            + ".\nAyni makineyi iki ajan okursa her vurus iki kez sayilir; bu kopya baslatilmadi.\n"
            "Kontrol:  pgrep -af alca_pi_agent   (tek satir gorunmeli)\n"
            "Servisi yeniden baslatmak icin:  sudo systemctl restart alca-pi-agent"
        ) from None
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


TIMESYNC_MARKER = Path("/run/systemd/timesync/synchronized")
TIMEDATECTL_COMMAND = ("timedatectl", "show", "--property=NTPSynchronized", "--value")


class ClockSyncMonitor:
    """Pi saatinin internetten eşitlenip eşitlenmediğini izler.

    Pi'de pilli saat (RTC) yoktur: açılışta saat son kapanıştaki değerden
    başlar ve internet gelip eşitlenene kadar geride kalır. O arada ölçülen
    vuruşun ``timestamp``'i yanlış olabilir. Ajan bunu her kayda
    ``clock_synced`` olarak yazar: true/false, bilinmiyorsa null.

    Servis saatin eşitlenmesini BEKLEMEZ (bkz. alca-pi-agent.service): internet
    yokken de vuruşlar sayılıp kuyruğa yazılmalı. Kontrol GPIO döngüsünü de
    bekletmez; ayrı iş parçacığında yapılır, döngü yalnız son değeri okur.

    Saat bu açılışta bir kez eşitlendiyse değer True kalır (yapışkan): uzun bir
    internet kesintisinde saat saniyeler düzeyinde kayar, zamanlar güvenilir
    kalır. Önce systemd-timesyncd'nin işaret dosyasına bakılır (ucuz); yoksa
    (chrony/ntpd) ``timedatectl``'e sorulur.
    """

    def __init__(
        self,
        *,
        marker: Path = TIMESYNC_MARKER,
        command: tuple[str, ...] = TIMEDATECTL_COMMAND,
        interval_seconds: float = 30.0,
    ):
        self.marker = Path(marker)
        self.command = tuple(command)
        self.interval_seconds = interval_seconds
        self.synced: bool | None = None

    def check(self) -> bool | None:
        if self.synced:
            return True
        try:
            if self.marker.exists():
                self.synced = True
                return True
        except OSError:
            pass
        try:
            result = subprocess.run(self.command, capture_output=True, text=True, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            return self.synced
        answer = result.stdout.strip().lower()
        if result.returncode == 0 and answer in {"yes", "no"}:
            self.synced = answer == "yes"
        return self.synced

    def run(self, stop: threading.Event) -> None:
        warned = False
        while not stop.is_set():
            if self.check():
                print("clock synchronized (clock_synced=true)", flush=True)
                return
            if self.synced is False and not warned:
                print(
                    "UYARI: Pi saati henuz internetten eslenmedi; kayitlar clock_synced=false ile gidiyor. "
                    "Kontrol: timedatectl",
                    flush=True,
                )
                warned = True
            stop.wait(self.interval_seconds)


def read_boot_id() -> str:
    """Bu açılışın kimliği; Pi yeniden başlayınca değişir. Okunamazsa ''."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return ""


class QueuedEvent(NamedTuple):
    """Kuyruğun başındaki, gönderilmeye hazır kayıt."""

    row_id: int
    payload: dict[str, Any]
    attempts: int  # şimdiye kadarki BAŞARISIZ deneme sayısı
    queued_at: str  # kuyruğa girdiği an, cihaz saatiyle (UTC ISO)
    # Kuyruğa girişten bu yana geçen süre, cihazın MONOTON saatiyle: saat
    # sonradan internetten düzeltilse (açılışta sıçrasa) bile doğrudur. Pi arada
    # yeniden başladıysa ya da kayıt eski sürümden kaldıysa None.
    queue_age_seconds: float | None


class PersistentQueue:
    def __init__(self, db_path: Path, *, boot_id: str | None = None, monotonic=time.monotonic):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        # time.monotonic() Linux'ta açılıştan beri sayar (CLOCK_MONOTONIC):
        # ajan yeniden başlasa da aynı açılışta tutarlıdır; açılış kimliği
        # değiştiyse karşılaştırılmaz.
        self.boot_id = read_boot_id() if boot_id is None else boot_id
        self._monotonic = monotonic
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    next_attempt_at TEXT NOT NULL DEFAULT '',
                    queued_monotonic REAL,
                    boot_id TEXT NOT NULL DEFAULT ''
                )
                """
            )
            self._ensure_events_column(conn, "next_attempt_at", "TEXT NOT NULL DEFAULT ''")
            # Sahadaki eski kuyruk dosyaları bu iki sütunu taşımaz.
            self._ensure_events_column(conn, "queued_monotonic", "REAL")
            self._ensure_events_column(conn, "boot_id", "TEXT NOT NULL DEFAULT ''")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS event_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    idempotency_key TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    response_code INTEGER,
                    response_body TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    sent_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=30)

    def _ensure_events_column(self, conn: sqlite3.Connection, name: str, definition: str) -> None:
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(events)").fetchall()}
        if name not in columns:
            conn.execute(f"ALTER TABLE events ADD COLUMN {name} {definition}")

    def get_state(self, key: str, default: str = "") -> str:
        with self.lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row else default

    def set_state(self, key: str, value: str) -> None:
        with self.lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def next_daily_values(self, delta: float, *, reset: bool, key_prefix: str = "") -> tuple[int, float, str]:
        """Günün sıra numarası ve toplamı. ``key_prefix`` sayacın sahibidir.

        Tek pinli (eski) düzen öneksiz anahtarları kullanır (``counter_day``,
        ``daily_sequence``, ``daily_total``); sahadaki kuyruk dosyaları bunları
        taşır. Çok girişli düzende her girişin kendi sayacı vardır
        (``input:<kod>:``). Okuma ve yazma tek işlemdedir: girişler ayrı iş
        parçacıklarında aynı dosyaya yazar.
        """
        today = datetime.now().date().isoformat()
        day_key, sequence_key, total_key = (
            f"{key_prefix}counter_day", f"{key_prefix}daily_sequence", f"{key_prefix}daily_total",
        )
        with self.lock, self._connect() as conn:
            stored = dict(
                conn.execute(
                    "SELECT key, value FROM state WHERE key IN (?, ?, ?)", (day_key, sequence_key, total_key)
                ).fetchall()
            )
            stored_day = str(stored.get(day_key, today))
            if reset and stored_day != today:
                sequence = 0
                total = 0.0
                stored_day = today
            else:
                sequence = int(float(stored.get(sequence_key, "0") or 0))
                total = float(stored.get(total_key, "0") or 0)
            sequence += 1
            total += float(delta)
            conn.executemany(
                "INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ((day_key, stored_day), (sequence_key, str(sequence)), (total_key, str(total))),
            )
        return sequence, total, stored_day

    def put(self, payload: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        body = json.dumps(payload, ensure_ascii=False)
        with self.lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO events
                    (idempotency_key, payload, created_at, next_attempt_at, queued_monotonic, boot_id)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (payload["idempotency_key"], body, now, now, self._monotonic(), self.boot_id),
            )
            conn.execute(
                "INSERT INTO event_log (idempotency_key, payload, status, created_at) VALUES (?, ?, ?, ?)",
                (payload["idempotency_key"], body, "queued", now),
            )

    def peek(self) -> QueuedEvent | None:
        now = datetime.now(timezone.utc).isoformat()
        with self.lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, payload, attempts, created_at, queued_monotonic, boot_id
                FROM events
                WHERE next_attempt_at = '' OR next_attempt_at <= ?
                ORDER BY id
                LIMIT 1
                """,
                (now,),
            ).fetchone()
        if not row:
            return None
        age: float | None = None
        if row[4] is not None and self.boot_id and row[5] == self.boot_id:
            elapsed = self._monotonic() - float(row[4])
            if elapsed >= 0:
                age = elapsed
        return QueuedEvent(int(row[0]), json.loads(row[1]), int(row[2]), str(row[3]), age)

    def mark_sent(self, row_id: int, payload: dict[str, Any], status_code: int, response_body: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.lock, self._connect() as conn:
            conn.execute("DELETE FROM events WHERE id = ?", (row_id,))
            conn.execute(
                """
                INSERT INTO event_log (idempotency_key, payload, status, response_code, response_body, created_at, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload["idempotency_key"],
                    json.dumps(payload, ensure_ascii=False),
                    "sent",
                    status_code,
                    response_body[:1000],
                    payload.get("timestamp", now),
                    now,
                ),
            )

    def fail(self, row_id: int, error: str, retry_after_seconds: float) -> None:
        next_attempt_at = (
            datetime.now(timezone.utc) + timedelta(seconds=max(1.0, retry_after_seconds))
        ).isoformat()
        with self.lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE events
                SET attempts = attempts + 1, last_error = ?, next_attempt_at = ?
                WHERE id = ?
                """,
                (error[:500], next_attempt_at, row_id),
            )


def retry_delay(config: Config, *, status_code: int | None, attempts: int, retry_after: str = "") -> float:
    if retry_after:
        try:
            return min(config.send_retry_max_seconds, max(1.0, float(retry_after)))
        except ValueError:
            pass
    if status_code in {400, 403, 404, 409, 422}:
        base = config.send_retry_validation_seconds
    elif status_code == 429:
        base = max(config.send_retry_base_seconds, 30.0)
    else:
        base = config.send_retry_base_seconds
    multiplier = 2 ** min(max(0, attempts), 6)
    return min(config.send_retry_max_seconds, max(1.0, base * multiplier))


def build_payload(
    config: Config,
    *,
    sequence: int,
    delta: float,
    total: float,
    measured_at: str,
    extra: dict[str, Any] | None = None,
    input_code: str | None = None,
) -> dict[str, Any]:
    """Ölçüm kaydı. ``input_code`` yalnız çok girişli düzende verilir.

    Tek pinli düzende gövde ve anahtar biçimi eskisiyle AYNIDIR (``input`` yok).
    Çok girişli düzende ``input`` alanı eklenir ve giriş kodu kayıt anahtarına
    girer: aynı Pi'nin iki girişi aynı gün aynı sıra numarasına gelse de
    anahtarlar ayrışır. Anahtar ölçüm anında kuyruğa yazılır, yeniden
    gönderimde değişmez.
    """
    key_parts = [config.device_token[:8], socket.gethostname()]
    if input_code:
        key_parts.append(input_code)
    key_parts += [datetime.now().date().isoformat(), str(sequence), uuid.uuid4().hex[:12]]
    payload: dict[str, Any] = {
        "token": config.device_token,
        "event_type": "quantity",
        "quantity_delta": round(delta, 2),
        "counter_value": round(total, 2),
        "counter": {
            "total": round(total, 2),
            "delta": round(delta, 2),
            "daily_sequence": sequence,
            "mode": config.measurement_mode,
            "unit": "count" if config.measurement_mode == "pulse" else config.duration_unit,
        },
        "gpio": {
            "bcm": config.gpio_bcm,
            "physical_pin": GPIO_TO_PHYSICAL_PIN.get(config.gpio_bcm),
            "gnd_physical_pin": 9,
        },
        "timestamp": measured_at,
        # Ölçen ajanın sürümü: kuyruğa ölçüm anında yazılır, gönderen ajan
        # değişse de (güncelleme) değişmez. Gönderenin sürümü agent_version.
        "measured_by_version": AGENT_VERSION,
        "host": socket.gethostname(),
        "note": config.note,
        "idempotency_key": "-".join(key_parts),
    }
    if extra:
        payload.update(extra)
    if input_code:
        payload["input"] = input_code
    if config.line_id:
        payload["line_id"] = int(config.line_id)
        payload["line"] = int(config.line_id)
    if config.station_code:
        payload["station_code"] = config.station_code
    if config.operator_id:
        payload["operator_id"] = config.operator_id
    return payload


def transport_payload(
    item: QueuedEvent, *, now: datetime | None = None, config: Config | None = None
) -> dict[str, Any]:
    """Kuyruktaki ölçümü, bu gönderim denemesinin bilgileriyle birlikte döndürür.

    Kuyruktaki kayıt değişmez; bu alanlar her denemede yeniden hesaplanır:
    - agent_version: GÖNDEREN ajanın sürümü (alan yoksa eski ajan gönderdi).
    - measured_by_version: ÖLÇEN ajanın sürümü; kuyruktaki kayıttan gelir,
      burada yalnız yoksa null yazılır: kayıt bu alanı bilmeyen eski bir
      ajanın kuyruğundan kalmıştır. Gönderen sürümle karıştırılmaz.
    - queued_at: kuyruğa girdiği an (cihaz saati).
    - sent_at: bu gönderimin anı (cihaz saati). Sunucu ``sunucu_saati - sent_at``
      ile Pi saatinin sapmasını bulup ölçüm zamanını düzeltebilir.
    - attempts: bu gönderim kaçıncı deneme (ilk gönderimde 1).
    - queue_age_seconds: ölçümden bu gönderime geçen süre, monoton saatle
      (Pi saati arada sıçrasa bile doğru). Pi yeniden başladıysa gönderilmez.
    - station_code: ``config`` verilirse GÖNDERİM anındaki ayardan gelir (boşsa
      alan gönderilmez, sunucu cihazın istasyonunu kullanır). İstasyon kodu sabit
      bir ayardır; yanlış yazılmış kodla sunucunun reddettiği kayıt (01.12.2026:
      GIBEN ≠ GIBEN-1) ayar düzeltilince kendiliğinden gider, kuyrukta takılmaz.
    Kayıt tekrarını ``idempotency_key`` önler; o değişmez.
    """
    body = dict(item.payload)
    if config is not None:
        if config.station_code:
            body["station_code"] = config.station_code
        else:
            body.pop("station_code", None)
    body["agent_version"] = AGENT_VERSION
    body.setdefault("measured_by_version", None)
    body["queued_at"] = item.queued_at
    body["sent_at"] = (now or datetime.now(timezone.utc)).isoformat()
    body["attempts"] = item.attempts + 1
    if item.queue_age_seconds is not None:
        body["queue_age_seconds"] = round(item.queue_age_seconds, 3)
    return body


def sender_loop(config: Config, events: PersistentQueue, stop: threading.Event) -> None:
    session = requests.Session()
    while not stop.is_set():
        item = events.peek()
        if not item:
            stop.wait(0.5)
            continue
        payload = transport_payload(item, config=config)
        try:
            response = session.post(config.endpoint, json=payload, timeout=config.timeout)
            if 200 <= response.status_code < 300:
                events.mark_sent(item.row_id, payload, response.status_code, response.text)
                total = (payload.get("counter") or {}).get("total")
                giris = f" input={payload['input']}" if payload.get("input") else ""
                print(
                    f"sent {payload['idempotency_key']}{giris} total={total} attempts={payload['attempts']}",
                    flush=True,
                )
            else:
                error = f"HTTP {response.status_code}: {response.text[:300]}"
                delay = retry_delay(
                    config,
                    status_code=response.status_code,
                    attempts=item.attempts,
                    retry_after=response.headers.get("Retry-After", ""),
                )
                events.fail(item.row_id, error, delay)
                print(f"{error} retry_in={delay:.0f}s", file=sys.stderr, flush=True)
                stop.wait(min(delay, 30.0))
        except requests.RequestException as exc:
            delay = retry_delay(config, status_code=None, attempts=item.attempts)
            events.fail(item.row_id, str(exc), delay)
            print(f"send failed: {exc} retry_in={delay:.0f}s", file=sys.stderr, flush=True)
            stop.wait(min(delay, 30.0))


def enqueue_measurement(
    config: Config,
    events: PersistentQueue,
    *,
    delta: float,
    extra: dict[str, Any] | None = None,
    clock_synced: bool | None = None,
    input_code: str | None = None,
) -> None:
    # Çok girişli düzende her girişin günlük sayacı ve sıra numarası ayrıdır.
    sequence, total, day = events.next_daily_values(
        delta, reset=config.daily_reset, key_prefix=f"input:{input_code}:" if input_code else "",
    )
    payload = build_payload(
        config,
        sequence=sequence,
        delta=delta,
        total=total,
        measured_at=datetime.now(timezone.utc).isoformat(),
        # clock_synced ÖLÇÜM anındaki durumdur: timestamp'e güvenilir mi?
        extra={"counter_day": day, "clock_synced": clock_synced, **(extra or {})},
        input_code=input_code,
    )
    events.put(payload)
    print(
        f"{_etiket(input_code)}{config.measurement_mode} delta={delta:.4f} total={total:.4f} seq={sequence}",
        flush=True,
    )


def _etiket(input_code: str | None) -> str:
    """Günlük satırının öneki: çok girişli düzende ``[kod] ``, tek pinde boş."""
    return f"[{input_code}] " if input_code else ""


def _close_pin(pin: Any) -> None:
    """GPIO aygıtını bırakır: giriş düzeni değişince aynı pin yeniden açılabilsin."""
    close = getattr(pin, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 (gpiozero arka uca göre farklı hata verir)
            pass


class KenarYakalayici:
    """Yoklamanın kaçırdığı kısa aktif titreşimi yakalar ve ``uzatma`` saniye aktif gösterir.

    Saha (27.11.2026, kilit açma makinesi): röle işte bobini titreştiriyor, NC
    kontak milisaniyenin altında açılıp kapanıyor; 1 ms yoklama titreşimlerin
    yalnız bir kısmını, tek örnekte görüyordu (dedektör tek örneği kararlı
    saymaz) ve iş sayılmıyordu. Pinin aktif kenarı gpiozero geri çağrısıyla
    (çekirdek kenar olayı) ``isaretle`` olur; ``deger`` o andan ``uzatma``
    saniye boyunca aktif seviyeyi döner. Yoklamada aktif görülen örnek de
    işaretler. Böylece her titreşim dedektöre en az ``uzatma`` süreli kararlı
    bir aktiflik olarak gelir; aralarında ``pulse_rearm_seconds``'tan kısa boşluk
    olan titreşimler tek iş sayılır.
    """

    def __init__(self, active_level: bool, uzatma: float, saat=None):
        self.active_level = bool(active_level)
        self.uzatma = max(0.0, float(uzatma))
        self._saat = saat or time.monotonic
        self._son = float("-inf")
        self._kilit = threading.Lock()
        self.yakalanan = 0

    def isaretle(self, *_args: Any) -> None:
        with self._kilit:
            self._son = self._saat()
            self.yakalanan += 1

    def deger(self, ham: bool, now: float) -> bool:
        if bool(ham) == self.active_level:
            with self._kilit:
                self._son = max(self._son, now)
            return self.active_level
        with self._kilit:
            son = self._son
        if now - son < self.uzatma:
            return self.active_level
        return bool(ham)

    def bagla(self, pin: Any) -> bool:
        """Pinin aktif kenarına bağlanır (pull_up=True'da okunan 0 = gpiozero 'deactivated')."""
        ozellik = "when_activated" if self.active_level else "when_deactivated"
        try:
            setattr(pin, ozellik, self.isaretle)
        except Exception as exc:  # noqa: BLE001 (arka uç kenar olayını desteklemiyorsa yoklama sürer)
            print(f"KISA TITRESIM YAKALAMA BAGLANAMADI ({exc}); yalniz yoklama ile okunuyor.", flush=True)
            return False
        return True


class PulseCycleDetector:
    """Accept only a complete, stable inactive -> active -> inactive cycle."""

    def __init__(
        self,
        *,
        active_level: bool,
        min_active_seconds: float,
        rearm_seconds: float,
        max_active_seconds: float,
        min_interval_seconds: float,
        min_cycle_seconds: float = 0.0,
    ):
        self.active_level = active_level
        self.min_active_seconds = max(0.0, min_active_seconds)
        self.min_cycle_seconds = max(0.0, min_cycle_seconds)
        self.rearm_seconds = max(0.0, rearm_seconds)
        self.max_active_seconds = max(0.0, max_active_seconds)
        self.min_interval_seconds = max(0.0, min_interval_seconds)
        self.stable_value: bool | None = None
        self.candidate_value: bool | None = None
        self.candidate_since = 0.0
        self.inactive_since: float | None = None
        self.active_started_at: float | None = None
        self.last_emitted_at = float("-inf")

    def feed(self, value: bool, now: float) -> dict[str, Any] | None:
        value = bool(value)
        if self.stable_value is None:
            self.stable_value = value
            self.candidate_value = value
            self.candidate_since = now
            if value != self.active_level:
                self.inactive_since = now
            return None

        if value != self.candidate_value:
            self.candidate_value = value
            self.candidate_since = now
            return None

        if value == self.stable_value:
            return None

        required_stable = self.min_active_seconds if value == self.active_level else self.rearm_seconds
        if now - self.candidate_since < required_stable:
            return None

        previous = self.stable_value
        self.stable_value = value

        if value == self.active_level:
            inactive_for = (
                self.candidate_since - self.inactive_since
                if self.inactive_since is not None
                else 0.0
            )
            if previous != self.active_level and inactive_for >= self.rearm_seconds:
                self.active_started_at = self.candidate_since
            else:
                self.active_started_at = None
            return None

        self.inactive_since = self.candidate_since
        if previous != self.active_level or self.active_started_at is None:
            return None

        started_at = self.active_started_at
        ended_at = self.candidate_since
        active_seconds = max(0.0, ended_at - started_at)
        self.active_started_at = None
        if active_seconds < self.min_active_seconds:
            return None
        # started_at/ended_at: aktifliğin başı ve sonu (monoton saat). Ajan
        # kullanmaz; diagnose_gpio.py çevrim ve bekleme sürelerini buradan ölçer.
        timing = {"active_seconds": active_seconds, "started_at": started_at, "ended_at": ended_at}
        if self.max_active_seconds > 0 and active_seconds > self.max_active_seconds:
            return {"accepted": False, "reason": "active_too_long", **timing}
        if self.min_cycle_seconds > 0 and active_seconds < self.min_cycle_seconds:
            return {"accepted": False, "reason": "too_short", **timing}
        if ended_at - self.last_emitted_at < self.min_interval_seconds:
            return {"accepted": False, "reason": "rate_limited", **timing}
        self.last_emitted_at = ended_at
        return {"accepted": True, **timing}


class DurationCycleDetector:
    """Measure only stable active intervals after an inactive baseline."""

    def __init__(
        self,
        *,
        active_level: bool,
        start_stable_seconds: float,
        stop_stable_seconds: float,
        dropout_grace_seconds: float = 0.0,
    ):
        self.active_level = active_level
        self.start_stable_seconds = max(0.0, start_stable_seconds)
        self.stop_stable_seconds = max(0.0, stop_stable_seconds)
        self.dropout_grace_seconds = max(0.0, dropout_grace_seconds)
        self.stable_value: bool | None = None
        self.candidate_value: bool | None = None
        self.candidate_since = 0.0
        self.armed = False
        self.active_started_at: float | None = None
        self.ignored_dropout_count = 0
        self.ignored_dropout_seconds = 0.0

    @property
    def required_stop_seconds(self) -> float:
        return max(self.stop_stable_seconds, self.dropout_grace_seconds)

    def feed(self, value: bool, now: float) -> dict[str, Any] | None:
        value = bool(value)
        if self.stable_value is None:
            self.stable_value = value
            self.candidate_value = value
            self.candidate_since = now
            self.armed = False
            return None

        if value != self.candidate_value:
            ignored_dropout: dict[str, Any] | None = None
            if (
                self.stable_value == self.active_level
                and self.active_started_at is not None
                and self.candidate_value != self.active_level
                and value == self.active_level
            ):
                dropout_seconds = max(0.0, now - self.candidate_since)
                if dropout_seconds < self.required_stop_seconds:
                    self.ignored_dropout_count += 1
                    self.ignored_dropout_seconds += dropout_seconds
                    ignored_dropout = {
                        "event": "dropout_ignored",
                        "dropout_seconds": dropout_seconds,
                    }
            self.candidate_value = value
            self.candidate_since = now
            return ignored_dropout

        if value == self.stable_value:
            if (
                value != self.active_level
                and not self.armed
                and self.active_started_at is None
                and now - self.candidate_since >= self.required_stop_seconds
            ):
                self.armed = True
            return None

        required_stable = (
            self.start_stable_seconds
            if value == self.active_level
            else self.required_stop_seconds
        )
        if now - self.candidate_since < required_stable:
            return None

        previous = self.stable_value
        self.stable_value = value
        if value == self.active_level:
            if self.armed and previous != self.active_level:
                self.active_started_at = self.candidate_since
                self.armed = False
                self.ignored_dropout_count = 0
                self.ignored_dropout_seconds = 0.0
                return {"event": "started", "started_at": self.active_started_at}
            return None

        self.armed = True
        if previous != self.active_level or self.active_started_at is None:
            return None
        started_at = self.active_started_at
        self.active_started_at = None
        return {
            "event": "stopped",
            "started_at": started_at,
            "ended_at": self.candidate_since,
            "elapsed_seconds": max(0.0, self.candidate_since - started_at),
            "ignored_dropout_count": self.ignored_dropout_count,
            "ignored_dropout_seconds": self.ignored_dropout_seconds,
        }


def run_pulse_mode(
    config: Config,
    events: PersistentQueue,
    stop: threading.Event,
    clock: ClockSyncMonitor | None = None,
    input_code: str | None = None,
) -> None:
    etiket = _etiket(input_code)
    pin = DigitalInputDevice(config.gpio_bcm, pull_up=config.pull_up)
    try:
        active_level = pulse_active_level(config.pulse_edge)
        if config.pulse_edge == "both":
            print(
                f"{etiket}NOT: ALCA_PULSE_EDGE=both, 'rising' ile ayni calisir: her tam 0->1->0 cevrimi 1 adet "
                "sayilir, her degisim ayri sayilmaz. Karisiklik olmasin diye 'rising' yazilabilir.",
                flush=True,
            )
        detector = PulseCycleDetector(
            active_level=active_level,
            min_active_seconds=config.pulse_min_active_seconds,
            rearm_seconds=config.pulse_rearm_seconds,
            max_active_seconds=config.pulse_max_active_seconds,
            min_interval_seconds=config.pulse_min_interval_seconds,
            min_cycle_seconds=config.pulse_min_cycle_seconds,
        )
        yakalayici = None
        if config.pulse_capture_seconds > 0:
            yakalayici = KenarYakalayici(active_level, config.pulse_capture_seconds)
            if not yakalayici.bagla(pin):
                yakalayici = None
        print(
            f"{etiket}pulse cycle detector started "
            + (f"gpio={config.gpio_bcm} " if input_code else "")
            + f"edge={config.pulse_edge} initial_value={int(bool(pin.value))} "
            f"poll={config.poll_interval_seconds}s min_active={config.pulse_min_active_seconds}s "
            f"rearm={config.pulse_rearm_seconds}s max_active={config.pulse_max_active_seconds}s "
            f"min_interval={config.pulse_min_interval_seconds}s"
            + (f" capture={config.pulse_capture_seconds}s" if yakalayici else "")
            + (f" min_cycle={config.pulse_min_cycle_seconds}s" if config.pulse_min_cycle_seconds > 0 else ""),
            flush=True,
        )
        uyari = seviye_uyarisi(config.pull_up, active_level, "pulse", initial=bool(pin.value))
        if uyari:
            print(f"{etiket}{uyari}", flush=True)
        takili_ipucu_yazildi = False
        while not stop.is_set():
            now = time.monotonic()
            deger = bool(pin.value)
            if yakalayici is not None:
                deger = yakalayici.deger(deger, now)
            result = detector.feed(deger, now)
            if result and result.get("accepted"):
                enqueue_measurement(
                    config,
                    events,
                    delta=1.0,
                    extra={
                        "pulse": {
                            "edge": config.pulse_edge,
                            "active_seconds": round(result["active_seconds"], 4),
                            "validated_cycle": True,
                        }
                    },
                    clock_synced=clock.synced if clock else None,
                    input_code=input_code,
                )
            elif result:
                print(
                    f"{etiket}pulse ignored reason={result['reason']} active={result['active_seconds']:.4f}s",
                    flush=True,
                )
                if result["reason"] == "active_too_long" and not takili_ipucu_yazildi:
                    # Kanıt: NO kontakta ters kenarın belirtisi (seviye_uyarisi). Bir kez.
                    takili_ipucu_yazildi = True
                    ipucu = seviye_uyarisi(config.pull_up, active_level, "pulse")
                    if ipucu:
                        print(f"{etiket}{ipucu}", flush=True)
            stop.wait(config.poll_interval_seconds)
    finally:
        _close_pin(pin)


def run_duration_mode(
    config: Config,
    events: PersistentQueue,
    stop: threading.Event,
    clock: ClockSyncMonitor | None = None,
    input_code: str | None = None,
) -> None:
    """Süre girişi.

    Giriş düzeni değiştiği için durduruluyorsa (``stop.cut_active_duration``,
    bkz. ReaderStop) o an süren çalışma o ana kadarki süresiyle kaydedilir;
    yoksa CRM'deki bir ayar değişikliği sürmekte olan çalışmayı silerdi. Servis
    durdurulurken davranış eskisi gibidir.
    """
    etiket = _etiket(input_code)
    pin = DigitalInputDevice(config.gpio_bcm, pull_up=config.pull_up)
    try:
        active_level = config.duration_active_level == "high"
        detector = DurationCycleDetector(
            active_level=active_level,
            start_stable_seconds=config.duration_start_stable_seconds,
            stop_stable_seconds=config.duration_stop_stable_seconds,
            dropout_grace_seconds=config.duration_dropout_grace_seconds,
        )
        started_at_utc: str | None = None
        dropout_log_count = 0
        dropout_log_seconds = 0.0
        last_dropout_log_at = 0.0

        def flush_dropout_log(now: float, *, force: bool = False) -> None:
            nonlocal dropout_log_count, dropout_log_seconds, last_dropout_log_at
            if not dropout_log_count:
                return
            log_interval = max(1.0, config.duration_dropout_log_interval_seconds)
            if not force and last_dropout_log_at and now - last_dropout_log_at < log_interval:
                return
            print(
                f"{etiket}duration input noise filtered "
                f"count={dropout_log_count} low_total={dropout_log_seconds:.3f}s",
                flush=True,
            )
            dropout_log_count = 0
            dropout_log_seconds = 0.0
            last_dropout_log_at = now

        def record(elapsed: float, ignored_count: int, ignored_seconds: float, *, cut: bool = False) -> None:
            ended_at = datetime.now(timezone.utc).isoformat()
            if elapsed < config.min_duration_seconds:
                print(f"{etiket}duration ignored elapsed={elapsed:.3f}s", flush=True)
                return
            delta = elapsed if config.duration_unit == "seconds" else elapsed / 60.0
            duration = {
                "started_at": started_at_utc,
                "ended_at": ended_at,
                "seconds": round(elapsed, 2),
                "is_final_chunk": True,
                "validated_cycle": True,
                "ignored_dropout_count": ignored_count,
                "ignored_dropout_seconds": round(ignored_seconds, 3),
                "dropout_grace_seconds": config.duration_dropout_grace_seconds,
            }
            if cut:
                # Çalışma bitmeden giriş düzeni değişti: süre o ana kadar ölçüldü.
                duration["cut_by_reconfigure"] = True
            enqueue_measurement(
                config,
                events,
                delta=delta,
                extra={"duration": duration},
                clock_synced=clock.synced if clock else None,
                input_code=input_code,
            )
            print(
                f"{etiket}duration stopped total_elapsed={elapsed:.3f}s" + (" (giris duzeni degisti)" if cut else ""),
                flush=True,
            )

        print(
            f"{etiket}duration cycle detector started "
            + (f"gpio={config.gpio_bcm} " if input_code else "")
            + f"active_level={config.duration_active_level} initial_value={int(bool(pin.value))} "
            f"start_stable={config.duration_start_stable_seconds}s "
            f"stop_stable={config.duration_stop_stable_seconds}s "
            f"dropout_grace={config.duration_dropout_grace_seconds}s",
            flush=True,
        )
        uyari = seviye_uyarisi(config.pull_up, active_level, "duration", initial=bool(pin.value))
        if uyari:
            print(f"{etiket}{uyari}", flush=True)
        while not stop.is_set():
            now = time.monotonic()
            result = detector.feed(bool(pin.value), now)
            if result and result["event"] == "started":
                started_at_utc = datetime.now(timezone.utc).isoformat()
                print(f"{etiket}duration started", flush=True)
            elif result and result["event"] == "dropout_ignored":
                dropout_log_count += 1
                dropout_log_seconds += result["dropout_seconds"]
                flush_dropout_log(now)
            elif result and result["event"] == "stopped":
                flush_dropout_log(now, force=True)
                record(result["elapsed_seconds"], result["ignored_dropout_count"], result["ignored_dropout_seconds"])
                started_at_utc = None
            stop.wait(config.poll_interval_seconds)
        flush_dropout_log(time.monotonic(), force=True)
        if getattr(stop, "cut_active_duration", False) and detector.active_started_at is not None:
            # Sinyal o an kısa bir kopmadaysa çalışma kopmanın başında biter.
            ended = (
                detector.candidate_since
                if detector.candidate_value != detector.active_level
                else time.monotonic()
            )
            record(
                max(0.0, ended - detector.active_started_at),
                detector.ignored_dropout_count,
                detector.ignored_dropout_seconds,
                cut=True,
            )
    finally:
        _close_pin(pin)


# ---------------------------------------------------------------------------
# Çok girişli (çok portlu) cihaz
#
# Girişler CRM'de tanımlanır (Cihaz & Veri > cihaz > Girişler) ve ajan onları
# POST {crm}/api/production/pi/config/ {"token": ...} ile alır:
#   {"device": {...}, "inputs": [{"code", "name", "gpio_bcm", "mode",
#    "agent_params"}], "config_version": "<hex>"}
# - inputs boş, sunucu bu adresi bilmiyor (404/405) ya da açılışta sunucuya
#   ulaşılamıyor ve önbellek yok: ESKİ tek pinli düzen, ortam ayarlarıyla
#   (ALCA_GPIO_BCM, ALCA_MEASUREMENT_MODE). Sahadaki Pi güncellemeden sonra
#   sunucu değişmeden eskisi gibi sayar.
# - inputs dolu: her giriş aynı süreçte kendi okuyucusuyla (iş parçacığı) ve
#   kendi süzgeç durumuyla okunur; kayıt "input": <kod> taşır, günlük sayaç ve
#   sıra numarası girişe aittir. Kuyruk tek ve ortaktır.
# - Son geçerli cevap kuyruk dosyasının yanında saklanır (config_cache_path);
#   açılışta önce o kullanılır (sayım ağı beklemez), sunucunun cevabı gelince
#   sürüm farklıysa düzen değişir.
# - Sürüm (config_version) değişince yalnız ayarı değişen girişlerin okuyucusu
#   durdurulup (GPIO bırakılır) yeniden açılır; değişmeyen giriş kesintisiz
#   sayar. Kuyruktaki kayıtlara dokunulmaz.
# Bu katman tokenı hiçbir günlük satırına ve önbelleğe yazmaz (önbellekte
# yalnız özeti, token_fingerprint; CRM'den gelen metinde geçse bile *** olur).
# ---------------------------------------------------------------------------

CONFIG_REFRESH_MIN_SECONDS = 30.0
# 404/405: sunucu bu adresi bilmiyor (eski sunucu). Sunucunun config_version'ı
# onaltılıktır; bu değer onunla karışmaz.
ESKI_SUNUCU_SURUMU = "eski-sunucu"
GIRIS_KODU = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# agent_params anahtarları: aynı ayarın ortam değişkeni adından ALCA_ öneki
# atılıp küçük harfe çevrilmiş hâli (1:1, ve Config alanının adı):
# ALCA_PULSE_EDGE -> pulse_edge. Ortam adının kendisi de (ALCA_PULSE_EDGE)
# kabul edilir. Verilmeyen anahtar ortam ayarından (env dosyası) gelir. Pin
# ve mod girişin kendi alanlarıdır (gpio_bcm, mode). Listede olmayan anahtar
# yok sayılır ve günlüğe yazılır; bilinen anahtarın bozuk değeri bütün
# düzeni reddettirir (mevcut düzen sürer): yanlış süzgeçle saymaktansa.
AGENT_PARAMS: dict[str, str] = {
    "pull_up": "evet_hayir",
    "poll_interval_seconds": "sure",
    "pulse_edge": "secim",
    "pulse_min_active_seconds": "sure",
    "pulse_rearm_seconds": "sure",
    "pulse_max_active_seconds": "sure",
    "pulse_min_interval_seconds": "sure",
    "pulse_capture_seconds": "sure",
    "pulse_min_cycle_seconds": "sure",
    "duration_unit": "secim",
    "min_duration_seconds": "sure",
    "duration_active_level": "secim",
    "duration_start_stable_seconds": "sure",
    "duration_stop_stable_seconds": "sure",
    "duration_dropout_grace_seconds": "sure",
    "duration_dropout_log_interval_seconds": "sure",
    "daily_reset": "evet_hayir",
}
AGENT_PARAM_SECENEKLERI: dict[str, tuple[str, ...]] = {
    "pulse_edge": ("rising", "falling", "both"),
    "duration_unit": ("seconds", "minutes"),
    "duration_active_level": ("high", "low"),
}
_EVET = {"1", "true", "yes", "on", "evet"}
_HAYIR = {"0", "false", "no", "off", "hayir"}

# Özel görevli pinler: okunabilir ama sinyal girişi olarak önerilmez (README).
RISKLI_PINLER = {
    0: "kart kimligi (ID EEPROM)",
    1: "kart kimligi (ID EEPROM)",
    2: "I2C, kartta kalici pull-up direnci var",
    3: "I2C, kartta kalici pull-up direnci var",
    14: "seri konsol (UART)",
    15: "seri konsol (UART)",
}


class ConfigError(ValueError):
    """CRM'den gelen giriş düzeni kullanılamaz; mevcut düzen sürer."""


def _param_alani(anahtar: Any) -> str:
    ad = str(anahtar).strip().lower()
    return ad[len("alca_"):] if ad.startswith("alca_") else ad


def _param_degeri(alan: str, deger: Any, ad: str) -> Any:
    tur = AGENT_PARAMS[alan]
    if tur == "evet_hayir":
        if isinstance(deger, bool):
            return deger
        if isinstance(deger, int) and deger in (0, 1):
            return bool(deger)
        if isinstance(deger, str) and deger.strip().lower() in _EVET | _HAYIR:
            return deger.strip().lower() in _EVET
        raise ConfigError(f"{ad} true/false olmali, gelen: {deger!r}")
    if tur == "secim":
        secenekler = AGENT_PARAM_SECENEKLERI[alan]
        if isinstance(deger, str) and deger.strip().lower() in secenekler:
            return deger.strip().lower()
        raise ConfigError(f"{ad} su degerlerden biri olmali: {', '.join(secenekler)}; gelen: {deger!r}")
    # sure: saniye, 0 ya da daha büyük sonlu sayı
    if isinstance(deger, bool) or not isinstance(deger, (int, float, str)):
        raise ConfigError(f"{ad} saniye (sayi) olmali, gelen: {deger!r}")
    try:
        sayi = float(deger)
    except ValueError:
        raise ConfigError(f"{ad} saniye (sayi) olmali, gelen: {deger!r}") from None
    if not math.isfinite(sayi) or sayi < 0 or (alan == "poll_interval_seconds" and sayi <= 0):
        raise ConfigError(f"{ad} gecersiz: {deger!r}")
    return sayi


def parse_agent_params(params: Any, *, etiket: str = "") -> tuple[dict[str, Any], list[str]]:
    """Bir girişin ``agent_params``'ı: (Config alanı -> değer, uyarılar).

    Bilinmeyen anahtar yok sayılır, uyarıya yazılır (değeri yazılmaz). Bilinen
    anahtarın bozuk değeri ``ConfigError``. diagnose_gpio.py da bunu kullanır.
    """
    if params in (None, ""):
        return {}, []
    if not isinstance(params, Mapping):
        raise ConfigError(f"{etiket}agent_params bir nesne olmali")
    degerler: dict[str, Any] = {}
    uyarilar: list[str] = []
    for ham, deger in params.items():
        alan = _param_alani(ham)
        if alan == "bounce_seconds":
            uyarilar.append(
                f"{etiket}agent_params.{ham} Temmuz 2026'dan beri kullanilmiyor; yok sayildi "
                "(suzgec pulse_* ayarlaridir)"
            )
            continue
        if alan in {"gpio_bcm", "measurement_mode", "mode"}:
            uyarilar.append(f"{etiket}agent_params.{ham} yok sayildi: pin ve mod girisin kendi alanidir")
            continue
        if alan not in AGENT_PARAMS:
            uyarilar.append(f"{etiket}agent_params.{ham} bilinmeyen ayar; yok sayildi")
            continue
        if alan in degerler:
            raise ConfigError(f"{etiket}agent_params.{alan} iki kez verildi")
        degerler[alan] = _param_degeri(alan, deger, f"{etiket}agent_params.{ham}")
    return degerler, uyarilar


@dataclass(frozen=True)
class ReaderSpec:
    """Bir okuyucu: tek pinli düzende ``code`` None. ``config`` o girişin
    ETKİN ayarıdır (pin, mod, süzgeç). İki spec eşitse okuyucu yeniden
    başlatılmaz; ad karşılaştırmaya girmez (yalnız günlük)."""

    code: str | None
    config: Config
    name: str = field(default="", compare=False)

    @property
    def key(self) -> str:
        return self.code or ""


class Plan(NamedTuple):
    """Uygulanacak giriş düzeni."""

    version: str | None  # None: sunucudan hiç cevap yok (ortam ayarı)
    specs: list[ReaderSpec]
    source: str  # "sunucu" | "onbellek" | "ortam"
    device: dict[str, Any]

    @property
    def legacy(self) -> bool:
        return len(self.specs) == 1 and self.specs[0].code is None


def legacy_spec(base: Config) -> ReaderSpec:
    return ReaderSpec(code=None, config=base)


def _pin_sayisi(deger: Any) -> int | None:
    if isinstance(deger, bool):
        return None
    if isinstance(deger, int):
        return deger
    if isinstance(deger, str) and deger.strip().isdigit():
        return int(deger.strip())
    return None


def reader_specs(base: Config, body: Mapping[str, Any]) -> tuple[list[ReaderSpec], list[str]]:
    """Sunucu cevabından okuyucular ve uyarılar. Giriş yoksa tek pinli düzen.

    Herhangi bir giriş kullanılamazsa (kod, pin, mod, ayar bozuk; aynı pin ya
    da kod iki kez) bütün düzen ``ConfigError`` ile reddedilir: yarım düzen
    bir girişi sessizce kaybederdi, aynı pini iki giriş okusa iki kez sayılırdı.
    """
    inputs = body.get("inputs")
    if inputs in (None, []):
        return [legacy_spec(base)], []
    if not isinstance(inputs, list):
        raise ConfigError("inputs bir liste olmali")
    specs: list[ReaderSpec] = []
    uyarilar: list[str] = []
    pinler: dict[int, str] = {}
    for sira, item in enumerate(inputs, 1):
        if not isinstance(item, Mapping):
            raise ConfigError(f"{sira}. giris bir nesne olmali")
        kod = str(item.get("code") or "").strip()
        if not GIRIS_KODU.match(kod):
            raise ConfigError(f"{sira}. girisin kodu gecersiz: {kod!r} (harf, rakam, _ ya da -; en cok 32)")
        etiket = f"giris {kod}: "
        pin = _pin_sayisi(item.get("gpio_bcm"))
        if pin is None or pin not in GPIO_TO_PHYSICAL_PIN:
            raise ConfigError(f"{etiket}gpio_bcm gecerli bir BCM pini degil (0-27): {item.get('gpio_bcm')!r}")
        mod = str(item.get("mode") or "").strip().lower()
        if mod not in {"pulse", "duration"}:
            raise ConfigError(f"{etiket}mode pulse ya da duration olmali: {item.get('mode')!r}")
        if any(spec.code == kod for spec in specs):
            raise ConfigError(f"giris kodu {kod} iki kez tanimli")
        if pin in pinler:
            raise ConfigError(
                f"GPIO{pin} iki giriste ({pinler[pin]}, {kod}): ayni pini iki giris okursa ayni sinyal iki kez sayilir"
            )
        pinler[pin] = kod
        degerler, param_uyarilari = parse_agent_params(item.get("agent_params"), etiket=etiket)
        uyarilar += param_uyarilari
        if pin in RISKLI_PINLER:
            uyarilar.append(f"{etiket}GPIO{pin} {RISKLI_PINLER[pin]}; sinyal icin onerilmez (README)")
        specs.append(
            ReaderSpec(
                code=kod,
                config=replace(base, gpio_bcm=pin, measurement_mode=mod, **degerler),
                name=str(item.get("name") or ""),
            )
        )
    return specs, uyarilar


def config_version_of(body: Mapping[str, Any]) -> str:
    """Sunucunun config_version'ı; yoksa girişlerin içeriğinden türetilir."""
    surum = str(body.get("config_version") or "").strip()
    if surum:
        return surum
    icerik = json.dumps(body.get("inputs") or [], sort_keys=True, ensure_ascii=False, default=str)
    return "icerik-" + hashlib.sha256(icerik.encode("utf-8")).hexdigest()[:16]


def token_fingerprint(token: str) -> str:
    """Önbelleğin hangi cihaza ait olduğu. Token geri çıkarılamaz."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def config_cache_path(queue_db: Path) -> Path:
    """Son geçerli giriş düzeni: kuyruk dosyasının yanında (kilit gibi)."""
    return queue_db.with_name(queue_db.name + ".config.json")


def read_config_cache(path: Path, token: str | None) -> dict[str, Any] | None:
    """Önbellekteki son geçerli cevap; yoksa, bozuksa ya da başka cihazın
    tokenına aitse None. ``token`` None ise sahiplik denetlenmez."""
    try:
        kayit = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        print(f"UYARI: giris duzeni onbellegi okunamadi ({path}): {exc.__class__.__name__}; kullanilmiyor", flush=True)
        return None
    if not isinstance(kayit, dict) or not isinstance(kayit.get("response"), dict):
        print(f"UYARI: giris duzeni onbellegi bozuk ({path}); kullanilmiyor", flush=True)
        return None
    if token is not None and kayit.get("token_fingerprint") != token_fingerprint(token):
        print(f"NOT: giris duzeni onbellegi baska bir cihaz tokenina ait ({path}); kullanilmiyor", flush=True)
        return None
    return kayit["response"]


def write_config_cache(path: Path, token: str, response: Mapping[str, Any]) -> None:
    kayit = {
        "token_fingerprint": token_fingerprint(token),
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "agent_version": AGENT_VERSION,
        "response": dict(response),
    }
    path = Path(path)
    gecici = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        gecici.write_text(json.dumps(kayit, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(gecici, path)
    except OSError as exc:
        print(f"UYARI: giris duzeni onbellege yazilamadi ({path}): {exc}", file=sys.stderr, flush=True)


class FetchResult(NamedTuple):
    kind: str  # "config" | "legacy_server" | "error"
    body: dict[str, Any] | None
    detail: str


def _gizle(metin: str, token: str) -> str:
    return metin.replace(token, "***") if token else metin


def fetch_device_config(config: Config, session: Any) -> FetchResult:
    """CRM'den giriş düzenini ister. Hiçbir hata dışarı taşmaz; token yazılmaz."""
    try:
        response = session.post(config.config_endpoint, json={"token": config.device_token}, timeout=config.timeout)
    except Exception as exc:  # noqa: BLE001 (requests.RequestException ve beklenmeyen her şey)
        return FetchResult("error", None, _gizle(f"baglanti hatasi: {exc.__class__.__name__}: {exc}", config.device_token))
    status_code = getattr(response, "status_code", None)
    if status_code in (404, 405):
        return FetchResult("legacy_server", None, f"HTTP {status_code}")
    if status_code == 403:
        return FetchResult(
            "error", None,
            "HTTP 403: CRM bu cihaz tokenini tanimiyor (ALCA_DEVICE_TOKEN ve CRM'de cihazin aktif oldugunu kontrol edin)",
        )
    text = str(getattr(response, "text", "") or "")
    if not isinstance(status_code, int) or not 200 <= status_code < 300:
        return FetchResult("error", None, _gizle(f"HTTP {status_code}: {text[:200]}", config.device_token))
    try:
        body = json.loads(text)
    except ValueError:
        return FetchResult("error", None, "cevap JSON degil")
    if not isinstance(body, dict):
        return FetchResult("error", None, "cevap bir nesne degil")
    return FetchResult("config", body, "")


def config_fetch_loop(config: Config, session: Any, results: "queue.Queue[FetchResult]", stop: threading.Event) -> None:
    """Giriş düzenini arka planda sorar: hemen, sonra her ``config_refresh_seconds``.

    Ağ hiçbir zaman okuyucuları ya da ana döngüyü bekletmez (DNS takılsa bile).
    """
    aralik = config.config_refresh_seconds
    while not stop.is_set():
        results.put(fetch_device_config(config, session))
        if aralik <= 0:
            return
        stop.wait(max(CONFIG_REFRESH_MIN_SECONDS, aralik))


def istasyon_kodu_uyarisi(ayar: str, cihazin: Any) -> str | None:
    """Ayardaki istasyon kodu CRM'deki cihazın istasyonundan farklıysa uyarı metni.

    01.12.2026: kurulumda "istasyon kodu" sorusuna makine adı yazılmıştı (GIBEN; CRM'de
    GIBEN-1) ve sunucu her kaydı reddediyordu. Kod isteğe bağlıdır; boşken cihazın kendi
    istasyonu kullanılır. Eski sunucu (alan yok) ya da boş ayar uyarı vermez.
    """
    ayar = (ayar or "").strip()
    cihazin = str(cihazin or "").strip()
    if not ayar or not cihazin or ayar == cihazin:
        return None
    return (
        f"ALCA_STATION_CODE={ayar} ama bu cihazin CRM'deki istasyonu {cihazin}. Kayitlar {ayar} "
        f"istasyonuna yazilmaya calisilir; o kod CRM'de yoksa sunucu reddeder. Cihazin kendi "
        f"istasyonu icin ALCA_STATION_CODE'u bos birakin: sudo nano /etc/alca-pi-agent.env, "
        f"sonra sudo systemctl restart alca-pi-agent"
    )


class DeviceConfigSource:
    """Giriş düzeninin kaynağı: sunucu cevabı, önbellek ya da ortam ayarı.

    Yalnız ana iş parçacığından kullanılır. Sürüm değişmedikçe yeni düzen
    üretmez (uyarılar her sürümde bir kez yazılır).
    """

    def __init__(self, base: Config, *, cache_path: Path):
        self.base = base
        self.cache_path = Path(cache_path)
        self.version: str | None = None
        self._cache_version: str | None = None
        self._reddedilen: str | None = None
        self._son_hata: str | None = None
        self._istasyon_uyarisi: str | None = None

    def legacy_plan(self, source: str = "ortam", version: str | None = None) -> Plan:
        return Plan(version, [legacy_spec(self.base)], source, {})

    def _yaz(self, metin: str, *, hata: bool = False) -> None:
        # CRM'deki bir değer yanlışlıkla token olsa bile günlüğe token yazılmaz.
        print(_gizle(metin, self.base.device_token), file=sys.stderr if hata else sys.stdout, flush=True)

    def plan_from(self, body: Mapping[str, Any], *, version: str, source: str) -> Plan:
        specs, uyarilar = reader_specs(self.base, body)
        for uyari in uyarilar:
            self._yaz(f"UYARI: {uyari}")
        device = body.get("device")
        device = dict(device) if isinstance(device, Mapping) else {}
        uyari = istasyon_kodu_uyarisi(self.base.station_code, device.get("station_code"))
        if uyari and uyari != self._istasyon_uyarisi:
            self._yaz(f"UYARI: {uyari}")
        self._istasyon_uyarisi = uyari
        return Plan(version, specs, source, device)

    def cached_plan(self) -> Plan | None:
        body = read_config_cache(self.cache_path, self.base.device_token)
        if body is None:
            return None
        version = config_version_of(body)
        try:
            plan = self.plan_from(body, version=version, source="onbellek")
        except ConfigError as exc:
            self._yaz(f"UYARI: onbellekteki giris duzeni kullanilamadi: {exc}")
            return None
        self._cache_version = version
        return plan

    def boot_plan(self, results: "queue.Queue[FetchResult]", *, wait_seconds: float) -> Plan:
        """Açılış düzeni. Önbellek varsa HEMEN o (sayım ağı beklemez; sunucunun
        cevabı gelince sürüm farklıysa düzen değişir). Yoksa sunucunun ilk
        cevabı en çok ``wait_seconds`` beklenir; gelmezse tek pinli düzen."""
        plan = self.cached_plan()
        if plan is not None:
            self.version = plan.version
            return plan
        try:
            result = results.get(timeout=max(0.0, wait_seconds))
        except queue.Empty:
            print(
                f"UYARI: CRM'den giris duzeni {wait_seconds:.0f} sn icinde alinamadi ve onbellek yok; "
                "tek pinli duzenle (ALCA_GPIO_BCM) baslaniyor. Cevap gelince gecilir.",
                flush=True,
            )
            return self.legacy_plan()
        plan = self.handle(result)
        return plan if plan is not None else self.legacy_plan()

    def handle(self, result: FetchResult) -> Plan | None:
        """Bir sunucu cevabı: düzen değiştiyse yeni Plan, değişmediyse ya da
        cevap kullanılamazsa None (mevcut düzen sürer)."""
        if result.kind == "error":
            if result.detail != self._son_hata:
                self._yaz(f"UYARI: CRM'den giris duzeni alinamadi: {result.detail}. Mevcut duzen suruyor.")
                self._son_hata = result.detail
            return None
        if self._son_hata is not None:
            self._yaz("CRM'den giris duzeni yeniden alinabiliyor.")
            self._son_hata = None
        if result.kind == "legacy_server":
            body: dict[str, Any] = {"config_version": ESKI_SUNUCU_SURUMU, "inputs": []}
        else:
            body = dict(result.body or {})
        version = config_version_of(body)
        if version == self.version:
            return None
        try:
            plan = self.plan_from(body, version=version, source="sunucu")
        except ConfigError as exc:
            if version != self._reddedilen:
                self._yaz(
                    f"HATA: CRM'deki giris duzeni kullanilamadi (surum {version[:16]}): {exc}. "
                    "Mevcut duzen suruyor; CRM'de Cihaz & Veri > cihaz > Girisler duzeltilmeli.",
                    hata=True,
                )
                self._reddedilen = version
            return None
        self.version = version
        if version != self._cache_version:
            write_config_cache(self.cache_path, self.base.device_token, body)
            self._cache_version = version
        return plan


def describe_plan(plan: Plan) -> str:
    kaynak = {"sunucu": "CRM", "onbellek": "onbellek (son CRM cevabi)", "ortam": "ayar dosyasi"}.get(plan.source, plan.source)
    if plan.legacy:
        config = plan.specs[0].config
        neden = "CRM'de giris tanimli degil" if plan.version else "CRM cevabi yok"
        if plan.version == ESKI_SUNUCU_SURUMU:
            neden = "CRM surumu giris duzenini bilmiyor"
        return (
            f"giris duzeni: TEK PIN ({neden}; kaynak: {kaynak}) mode={config.measurement_mode} "
            f"BCM GPIO{config.gpio_bcm} signal, physical pin 9 GND/Terra. pull_up={str(config.pull_up).lower()}"
        )
    girisler = "; ".join(
        f"{spec.code}=GPIO{spec.config.gpio_bcm} (fiziksel {GPIO_TO_PHYSICAL_PIN.get(spec.config.gpio_bcm)}) "
        f"{spec.config.measurement_mode}" + (f" '{spec.name}'" if spec.name else "")
        for spec in plan.specs
    )
    return (
        f"giris duzeni: COK GIRISLI, {len(plan.specs)} giris (surum {str(plan.version)[:16]}; kaynak: {kaynak}): "
        f"{girisler}. ALCA_GPIO_BCM ve ALCA_MEASUREMENT_MODE bu duzende kullanilmaz."
    )


class ReaderStop(threading.Event):
    """Bir okuyucunun durdurma işareti. ``cut_active_duration``: giriş düzeni
    değiştiği için duruyor; süre girişi o an süren çalışmayı kaydeder."""

    def __init__(self) -> None:
        super().__init__()
        self.cut_active_duration = False


def run_reader(spec: ReaderSpec, events: PersistentQueue, stop: ReaderStop, clock: ClockSyncMonitor | None) -> None:
    calistir = run_duration_mode if spec.config.measurement_mode == "duration" else run_pulse_mode
    calistir(spec.config, events, stop, clock, input_code=spec.code)


@dataclass
class _Okuyucu:
    spec: ReaderSpec
    stop: ReaderStop
    thread: threading.Thread | None = None
    failures: int = 0
    restart_at: float | None = None


class ReaderSupervisor:
    """Okuyucu iş parçacıkları: her giriş için bir tane, aynı süreçte.

    ``apply``: yalnız ayarı değişen ya da kalkan okuyucular durdurulur ve
    BİTMELERİ beklenir (GPIO bırakılır), ancak sonra yenileri açılır: aynı pin
    yeni düzende de kullanılabilir, iki okuyucu aynı pini birlikte okumaz.
    ``check``: beklenmedik biçimde duran (ör. pin açılamadı) okuyucu, öbür
    girişler saymayı sürdürürken artan aralıkla yeniden başlatılır.
    """

    def __init__(
        self,
        events: PersistentQueue,
        clock: ClockSyncMonitor | None = None,
        *,
        runner=run_reader,
        monotonic=time.monotonic,
        join_timeout: float = 5.0,
    ):
        self.events = events
        self.clock = clock
        self.runner = runner
        self._monotonic = monotonic
        self.join_timeout = join_timeout
        self.readers: dict[str, _Okuyucu] = {}

    def specs(self) -> list[ReaderSpec]:
        return [okuyucu.spec for okuyucu in self.readers.values()]

    def apply(self, specs: list[ReaderSpec]) -> None:
        istenen = {spec.key: spec for spec in specs}
        durdurulacak = [o for anahtar, o in self.readers.items() if istenen.get(anahtar) != o.spec]
        self._durdur(durdurulacak, cut=True)
        for okuyucu in durdurulacak:
            del self.readers[okuyucu.spec.key]
        for anahtar, spec in istenen.items():
            if anahtar not in self.readers:
                self.readers[anahtar] = self._baslat(spec)

    def stop_all(self) -> None:
        self._durdur(list(self.readers.values()), cut=False)
        self.readers.clear()

    def check(self) -> None:
        simdi = self._monotonic()
        for anahtar, okuyucu in list(self.readers.items()):
            if okuyucu.stop.is_set() or (okuyucu.thread is not None and okuyucu.thread.is_alive()):
                continue
            if okuyucu.restart_at is None:
                bekle = min(60.0, 5.0 * 2 ** min(okuyucu.failures, 4))
                okuyucu.restart_at = simdi + bekle
                print(
                    f"UYARI: {_etiket(okuyucu.spec.code)}GPIO{okuyucu.spec.config.gpio_bcm} okuyucusu durdu; "
                    f"{bekle:.0f} sn sonra yeniden baslatilacak",
                    file=sys.stderr,
                    flush=True,
                )
            elif simdi >= okuyucu.restart_at:
                self.readers[anahtar] = self._baslat(okuyucu.spec, failures=okuyucu.failures + 1)

    def _baslat(self, spec: ReaderSpec, *, failures: int = 0) -> _Okuyucu:
        okuyucu = _Okuyucu(spec=spec, stop=ReaderStop(), failures=failures)
        okuyucu.thread = threading.Thread(
            target=self._calistir, args=(okuyucu,), daemon=True, name=f"reader-{spec.key or 'gpio'}",
        )
        okuyucu.thread.start()
        return okuyucu

    def _calistir(self, okuyucu: _Okuyucu) -> None:
        try:
            self.runner(okuyucu.spec, self.events, okuyucu.stop, self.clock)
        except Exception:  # noqa: BLE001 (okuyucu düşse de öbür girişler sayar; check yeniden başlatır)
            print(
                f"HATA: {_etiket(okuyucu.spec.code)}GPIO{okuyucu.spec.config.gpio_bcm} okuyucusu hatayla durdu:\n"
                + traceback.format_exc(),
                file=sys.stderr,
                flush=True,
            )

    def _durdur(self, okuyucular: list[_Okuyucu], *, cut: bool) -> None:
        for okuyucu in okuyucular:
            okuyucu.stop.cut_active_duration = cut
            okuyucu.stop.set()
        for okuyucu in okuyucular:
            if okuyucu.thread is None:
                continue
            okuyucu.thread.join(timeout=self.join_timeout)
            if okuyucu.thread.is_alive():
                print(
                    f"UYARI: {_etiket(okuyucu.spec.code)}GPIO{okuyucu.spec.config.gpio_bcm} okuyucusu "
                    f"{self.join_timeout:.0f} sn icinde durmadi",
                    file=sys.stderr,
                    flush=True,
                )


def run_supervisor(
    config: Config,
    source: DeviceConfigSource,
    supervisor: ReaderSupervisor,
    results: "queue.Queue[FetchResult]",
    stop: threading.Event,
    *,
    tick: float = 1.0,
) -> None:
    """Ana döngü: açılış düzenini uygular, CRM'den gelen her cevabı işler,
    duran okuyucuyu yeniden başlatır. Dönüşte bütün okuyucular durmuştur."""
    plan = source.boot_plan(results, wait_seconds=config.timeout)
    print(describe_plan(plan), flush=True)
    supervisor.apply(plan.specs)
    try:
        while not stop.is_set():
            try:
                result = results.get(timeout=tick)
            except queue.Empty:
                result = None
            if result is not None and not stop.is_set():
                yeni = source.handle(result)
                if yeni is not None:
                    print(describe_plan(yeni), flush=True)
                    supervisor.apply(yeni.specs)
            supervisor.check()
    finally:
        supervisor.stop_all()


def bounce_notu() -> str | None:
    """Env dosyasında kalmış, artık okunmayan ayar için hatırlatma (iki adla da)."""
    anahtar, value = ayar_degeri(os.environ, "ALCA_BOUNCE_SECONDS")
    if not value:
        return None
    return (
        f"NOT: {anahtar} Temmuz 2026'dan beri kullanilmiyor (daha eski ajanda "
        "gpiozero Button bounce_time idi); ayar dosyasindan silinebilir. "
        "Sinyal suzgeci ALCA_PULSE_* ayarlaridir."
    )


def main() -> int:
    config = load_config()
    # Kuyruğa ve pine dokunmadan ÖNCE: ikinci kopya hiçbir şey okumadan çıkar.
    instance_lock = acquire_single_instance_lock(config.queue_db)  # noqa: F841 (süreç boyunca açık kalmalı)
    events = PersistentQueue(config.queue_db)
    stop = threading.Event()
    clock = ClockSyncMonitor()

    def handle_signal(signum, frame):  # noqa: ARG001
        stop.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    threading.Thread(target=clock.run, args=(stop,), daemon=True, name="clock-sync").start()
    sender = threading.Thread(target=sender_loop, args=(config, events, stop), daemon=True)
    sender.start()

    print(
        f"AL-CA ERP Pi agent {AGENT_VERSION} started. Endpoint={config.endpoint} "
        f"(giris duzeni: {config.config_endpoint})",
        flush=True,
    )
    notu = bounce_notu()
    if notu:
        print(notu, flush=True)

    # Giriş düzeni arka planda sorulur; okuyucular (her giriş ya da tek pin
    # için bir iş parçacığı) ana döngüden yönetilir. Kuyruk ve gönderici
    # ortaktır, düzen değişince dokunulmaz.
    results: queue.Queue[FetchResult] = queue.Queue()
    threading.Thread(
        target=config_fetch_loop, args=(config, requests.Session(), results, stop), daemon=True, name="device-config",
    ).start()
    run_supervisor(
        config,
        DeviceConfigSource(config, cache_path=config_cache_path(config.queue_db)),
        ReaderSupervisor(events, clock),
        results,
        stop,
    )

    sender.join(timeout=3)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
