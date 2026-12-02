#!/usr/bin/env python3
import sys
import types
import unittest

requests_module = types.ModuleType("requests")
requests_module.RequestException = Exception
requests_module.Session = object
sys.modules.setdefault("requests", requests_module)

gpiozero_module = types.ModuleType("gpiozero")
gpiozero_module.DigitalInputDevice = object
sys.modules.setdefault("gpiozero", gpiozero_module)

from alca_pi_agent import DurationCycleDetector, PulseCycleDetector


class PulseCycleDetectorTests(unittest.TestCase):
    def detector(self):
        return PulseCycleDetector(
            active_level=True,
            min_active_seconds=0.02,
            rearm_seconds=0.20,
            max_active_seconds=2.0,
            min_interval_seconds=0.20,
        )

    def test_constant_values_do_not_emit(self):
        detector = self.detector()
        for index in range(1000):
            self.assertIsNone(detector.feed(False, index / 100))

    def test_complete_stable_cycle_emits_once(self):
        detector = self.detector()
        detector.feed(False, 0.0)
        detector.feed(False, 0.3)
        detector.feed(True, 0.31)
        detector.feed(True, 0.34)
        detector.feed(False, 0.50)
        result = detector.feed(False, 0.71)
        self.assertTrue(result["accepted"])
        self.assertAlmostEqual(result["active_seconds"], 0.19)
        self.assertIsNone(detector.feed(False, 1.0))

    def test_starting_high_is_not_counted(self):
        detector = self.detector()
        detector.feed(True, 0.0)
        detector.feed(True, 1.0)
        detector.feed(False, 1.1)
        self.assertIsNone(detector.feed(False, 1.4))

    def test_short_noise_is_not_counted(self):
        detector = self.detector()
        detector.feed(False, 0.0)
        detector.feed(False, 0.3)
        detector.feed(True, 0.31)
        detector.feed(False, 0.315)
        self.assertIsNone(detector.feed(False, 0.6))

    def test_stuck_high_is_rejected_after_release(self):
        detector = self.detector()
        detector.feed(False, 0.0)
        detector.feed(False, 0.3)
        detector.feed(True, 0.31)
        detector.feed(True, 0.34)
        detector.feed(False, 3.0)
        result = detector.feed(False, 3.3)
        self.assertFalse(result["accepted"])
        self.assertEqual(result["reason"], "active_too_long")


class DurationCycleDetectorTests(unittest.TestCase):
    def detector(self):
        return DurationCycleDetector(
            active_level=True,
            start_stable_seconds=0.20,
            stop_stable_seconds=0.20,
            dropout_grace_seconds=0.20,
        )

    def test_chatter_does_not_start_or_stop(self):
        detector = self.detector()
        detector.feed(False, 0.0)
        detector.feed(True, 0.10)
        detector.feed(False, 0.15)
        detector.feed(True, 0.20)
        detector.feed(False, 0.25)
        self.assertIsNone(detector.feed(False, 0.50))

    def test_stable_interval_is_reported_once(self):
        detector = self.detector()
        detector.feed(False, 0.0)
        detector.feed(False, 0.3)
        detector.feed(True, 1.0)
        started = detector.feed(True, 1.21)
        self.assertEqual(started["event"], "started")
        detector.feed(False, 11.0)
        stopped = detector.feed(False, 11.21)
        self.assertEqual(stopped["event"], "stopped")
        self.assertAlmostEqual(stopped["elapsed_seconds"], 10.0)
        self.assertIsNone(detector.feed(False, 12.0))

    def test_starting_high_requires_inactive_baseline(self):
        detector = self.detector()
        detector.feed(True, 0.0)
        detector.feed(True, 1.0)
        detector.feed(False, 2.0)
        self.assertIsNone(detector.feed(False, 2.21))
        detector.feed(True, 3.0)
        started = detector.feed(True, 3.21)
        self.assertEqual(started["event"], "started")

    def test_short_low_dropout_does_not_split_duration(self):
        detector = DurationCycleDetector(
            active_level=True,
            start_stable_seconds=0.20,
            stop_stable_seconds=0.20,
            dropout_grace_seconds=1.50,
        )
        detector.feed(False, 0.0)
        detector.feed(False, 1.6)
        detector.feed(True, 2.0)
        self.assertEqual(detector.feed(True, 2.21)["event"], "started")

        detector.feed(False, 5.0)
        self.assertIsNone(detector.feed(False, 5.5))
        ignored = detector.feed(True, 5.6)
        self.assertEqual(ignored["event"], "dropout_ignored")
        self.assertAlmostEqual(ignored["dropout_seconds"], 0.6)

        detector.feed(False, 10.0)
        stopped = detector.feed(False, 11.51)
        self.assertEqual(stopped["event"], "stopped")
        self.assertAlmostEqual(stopped["elapsed_seconds"], 8.0)
        self.assertEqual(stopped["ignored_dropout_count"], 1)
        self.assertAlmostEqual(stopped["ignored_dropout_seconds"], 0.6)

    def test_low_longer_than_grace_is_real_stop(self):
        detector = DurationCycleDetector(
            active_level=True,
            start_stable_seconds=0.20,
            stop_stable_seconds=0.20,
            dropout_grace_seconds=1.50,
        )
        detector.feed(False, 0.0)
        detector.feed(False, 1.6)
        detector.feed(True, 2.0)
        detector.feed(True, 2.21)
        detector.feed(False, 5.0)
        stopped = detector.feed(False, 6.51)
        self.assertEqual(stopped["event"], "stopped")
        self.assertAlmostEqual(stopped["elapsed_seconds"], 3.0)


# ---------------------------------------------------------------------------
# Gönderim kuyruğu ve yeniden deneme beklemesi
#
# Bu sürümün asıl yeniliği bu: eski sürümde gönderilemeyen bir kayıt kuyruğun
# başında kalıyor, ARKASINDAKİ BÜTÜN KAYITLARI bloke ediyor ve beklemeden
# durmadan yeniden deneniyordu (sunucuya yük). Aşağıdaki testler bunu kilitler.
# ---------------------------------------------------------------------------

import sqlite3
import tempfile
from pathlib import Path

from alca_pi_agent import Config, PersistentQueue, retry_delay, transport_payload


def _config(**degerler):
    return Config(crm_url="https://ornek.test", device_token="test", **degerler)


class RetryDelayTests(unittest.TestCase):
    def test_gecersiz_kayit_uzun_bekler(self):
        # 400/403/404/409/422: sunucu "bu kayıt böyle kabul edilmez" dedi.
        # Hemen yeniden denemek aynı cevabı alır; 60 sn taban.
        self.assertEqual(retry_delay(_config(), status_code=400, attempts=0), 60.0)
        self.assertEqual(retry_delay(_config(), status_code=422, attempts=1), 120.0)

    def test_gecici_hata_kisa_baslar_ve_katlanir(self):
        self.assertEqual(retry_delay(_config(), status_code=500, attempts=0), 5.0)
        self.assertEqual(retry_delay(_config(), status_code=500, attempts=1), 10.0)
        self.assertEqual(retry_delay(_config(), status_code=None, attempts=2), 20.0)

    def test_bekleme_ust_sinirda_kapanir(self):
        # 5 × 2^6 = 320 olurdu; üst sınır 300.
        self.assertEqual(retry_delay(_config(), status_code=500, attempts=50), 300.0)

    def test_hiz_siniri_en_az_otuz_saniye(self):
        self.assertEqual(retry_delay(_config(), status_code=429, attempts=0), 30.0)

    def test_sunucunun_retry_after_basligina_uyulur(self):
        self.assertEqual(retry_delay(_config(), status_code=503, attempts=0, retry_after="12"), 12.0)
        # Sunucu makul olmayan bir süre isterse üst sınır geçerli.
        self.assertEqual(retry_delay(_config(), status_code=503, attempts=0, retry_after="9999"), 300.0)

    def test_bozuk_retry_after_hesaplanan_sureye_duser(self):
        self.assertEqual(retry_delay(_config(), status_code=500, attempts=0, retry_after="yarin"), 5.0)


class PersistentQueueTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "kuyruk.sqlite3"

    def tearDown(self):
        self._tmp.cleanup()

    def test_reddedilen_kayit_arkasindakileri_bloke_etmez(self):
        kuyruk = PersistentQueue(self.db)
        kuyruk.put({"idempotency_key": "A"})
        kuyruk.put({"idempotency_key": "B"})

        oge = kuyruk.peek()
        self.assertEqual(oge.payload["idempotency_key"], "A")

        kuyruk.fail(oge.row_id, "400 geçersiz kayıt", retry_after_seconds=60)

        # A 60 sn ertelendi; sıradaki kayıt beklemeden gönderilebilmeli.
        self.assertEqual(kuyruk.peek().payload["idempotency_key"], "B")

    def test_eski_surumun_kuyrugu_guncellemede_kaybolmaz(self):
        # Sahadaki Pi'ler bu dosyayı eski şemayla (next_attempt_at sütunu YOK)
        # tutuyor. Güncellemeden sonra içindeki bekleyen kayıt gönderilebilmeli.
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                """
                CREATE TABLE events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                "INSERT INTO events (idempotency_key, payload, created_at) VALUES (?, ?, ?)",
                ("ESKI-1", '{"idempotency_key": "ESKI-1"}', "2026-07-30T10:00:00+00:00"),
            )

        kuyruk = PersistentQueue(self.db)

        oge = kuyruk.peek()
        self.assertIsNotNone(oge, "eski sürümden kalan bekleyen kayıt kayboldu")
        self.assertEqual(oge.payload["idempotency_key"], "ESKI-1")
        # Eski satırda monoton saat ve açılış kimliği yok: kuyruğa giriş anı
        # satırın created_at'inden gelir, bekleme süresi bilinmez (gönderilmez).
        self.assertEqual(oge.queued_at, "2026-07-30T10:00:00+00:00")
        self.assertIsNone(oge.queue_age_seconds)
        govde = transport_payload(oge)
        self.assertEqual(govde["attempts"], 1)
        self.assertEqual(govde["queued_at"], "2026-07-30T10:00:00+00:00")
        self.assertNotIn("queue_age_seconds", govde)
        # Kaydı yeni ajan gönderiyor ama ölçen eski ajandı: ölçen sürüm boş
        # (null) gider, gönderen sürümle karıştırılmaz.
        self.assertIn("measured_by_version", govde)
        self.assertIsNone(govde["measured_by_version"])
        self.assertIn("agent_version", govde)


class EnvTests(unittest.TestCase):
    """Env dosyasında boş bırakılmış satır ajanı çökertmemeli."""

    ANAHTARLAR = (
        "ALCA_POLL_INTERVAL_SECONDS", "ALCA_SEND_RETRY_BASE_SECONDS",
        "ALCA_DURATION_DROPOUT_GRACE_SECONDS", "ALCA_QUEUE_DB", "ALCA_MEASUREMENT_MODE",
        "ALCA_BOUNCE_SECONDS",
    )

    def setUp(self):
        import os
        self._os = os
        self._eski = {k: os.environ.get(k) for k in self.ANAHTARLAR + ("ALCA_CRM_URL", "ALCA_DEVICE_TOKEN")}
        os.environ["ALCA_CRM_URL"] = "https://ornek.test"
        os.environ["ALCA_DEVICE_TOKEN"] = "test"

    def tearDown(self):
        for k, v in self._eski.items():
            if v is None:
                self._os.environ.pop(k, None)
            else:
                self._os.environ[k] = v

    def test_bos_birakilan_ayarlar_ondegere_duser(self):
        from alca_pi_agent import load_config
        for k in self.ANAHTARLAR:
            self._os.environ[k] = ""
        config = load_config()   # eskiden burada float("") ile çöküyordu
        self.assertEqual(config.poll_interval_seconds, 0.002)
        self.assertEqual(config.send_retry_base_seconds, 5.0)
        self.assertEqual(config.duration_dropout_grace_seconds, 1.50)
        self.assertEqual(str(config.queue_db), "/var/lib/alca-pi-agent/machine_events.sqlite3")
        self.assertEqual(config.measurement_mode, "pulse")

    def test_bozuk_sayi_traceback_degil_ne_yapilacagini_soyler(self):
        # 2026-09-21 saha arizasi: tek satirlik kurulumda sihirbaz betigin kendi
        # satirlarini cevap sandi ve bu degeri yazdi; ajan her acilista traceback
        # verip coktu. Artik ayarin adini ve duzeltme komutunu soyluyor.
        from alca_pi_agent import load_config
        self._os.environ["ALCA_PULSE_REARM_SECONDS"] = 'echo "  sudo systemctl restart alca-pi-agent"'
        try:
            with self.assertRaises(SystemExit) as ctx:
                load_config()
        finally:
            self._os.environ.pop("ALCA_PULSE_REARM_SECONDS", None)
        mesaj = str(ctx.exception.code)
        self.assertIn("ALCA_PULSE_REARM_SECONDS", mesaj)
        self.assertIn("install.sh --configure", mesaj)

    def test_kullanilmayan_bounce_ayari_ajani_cokertmez(self):
        # ALCA_BOUNCE_SECONDS Temmuz 2026'dan (391b844) beri kullanilmiyor; daha
        # eski ajanda gpiozero Button bounce_time idi. 2026-09-21'deki cop deger
        # tam da bu anahtara yazilmisti; kullanilmayan bir ayar yuzunden ajan
        # acilmamazlik etmemeli.
        from alca_pi_agent import load_config
        self._os.environ["ALCA_BOUNCE_SECONDS"] = 'echo "  sudo systemctl restart alca-pi-agent"'
        config = load_config()
        self.assertFalse(hasattr(config, "bounce_time"))


# ---------------------------------------------------------------------------
# 2026-09-30: sinyal güvenilirliği (tasarım B3)
#
# Bir makinenin sinyal gürültüsü binlerce sahte vuruş üretti. Sunucu tarafı
# koruması ayrı; burada ajanın payı: öndeğerler DEĞİŞMEZ (ürün tarafsız), 'both'
# belgesi koda uyar, aynı Pi'de ikinci ajan çalışamaz, her kayıt sürüm / saat
# durumu / gönderim bilgisi taşır, ayar makine türüne göre değil ölçüme göre
# önerilir.
# ---------------------------------------------------------------------------

import argparse
import bisect
import contextlib
import importlib
import io
import json
import os
import random
import re
import shutil
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import fields
from datetime import datetime, timezone
from unittest import mock

import diagnose_gpio
import alca_pi_agent
from alca_pi_agent import (
    AGENT_VERSION,
    DEFAULT_PULSE_MIN_INTERVAL_SECONDS,
    ClockSyncMonitor,
    acquire_single_instance_lock,
    enqueue_measurement,
    load_config,
    lock_path_for,
    min_interval_suggestion,
    pulse_active_level,
    sender_loop,
)

BURASI = Path(__file__).resolve().parent


@contextmanager
def _ortam(**degerler):
    """Yalnız verilen ALCA_* ayarlarıyla çalıştırır; diğer ALCA_*/UDAR_* ayarları yok sayılır."""
    temiz = {k: v for k, v in os.environ.items() if not k.startswith(("ALCA_", "UDAR_"))}
    temiz.update({"ALCA_CRM_URL": "https://ornek.test", "ALCA_DEVICE_TOKEN": "test"})
    temiz.update(degerler)
    with mock.patch.dict(os.environ, temiz, clear=True):
        yield


def _env_ornegi():
    """alca-pi-agent.env.example içindeki (yorum olmayan) KEY=VALUE satırları."""
    ayarlar = {}
    for satir in (BURASI / "alca-pi-agent.env.example").read_text(encoding="utf-8").splitlines():
        satir = satir.strip()
        if satir and not satir.startswith("#") and "=" in satir:
            anahtar, deger = satir.split("=", 1)
            ayarlar[anahtar] = deger
    return ayarlar


class OndegerTests(unittest.TestCase):
    """Öndeğerler ürün tarafsızdır ve DEĞİŞMEZ: değişirse sahadaki her kurulumun sayımı değişir."""

    BEKLENEN = {
        "pull_up": False,
        "pulse_edge": "rising",
        "poll_interval_seconds": 0.002,
        "pulse_min_active_seconds": 0.02,
        "pulse_rearm_seconds": 0.20,
        "pulse_max_active_seconds": 10.0,
        "pulse_min_interval_seconds": 0.20,
    }

    def test_ayar_yokken_ondegerler(self):
        with _ortam():
            config = load_config()
        for alan, deger in self.BEKLENEN.items():
            with self.subTest(alan=alan):
                self.assertEqual(getattr(config, alan), deger)
        self.assertEqual(DEFAULT_PULSE_MIN_INTERVAL_SECONDS, 0.20)

    def test_ornek_env_dosyasi_ayni_ondegerleri_yazar(self):
        ornek = _env_ornegi()
        self.assertEqual(ornek["ALCA_PULL_UP"], "false")
        self.assertEqual(ornek["ALCA_PULSE_EDGE"], "rising")
        self.assertEqual(float(ornek["ALCA_PULSE_MIN_ACTIVE_SECONDS"]), 0.02)
        self.assertEqual(float(ornek["ALCA_PULSE_REARM_SECONDS"]), 0.20)
        self.assertEqual(float(ornek["ALCA_PULSE_MAX_ACTIVE_SECONDS"]), 10.0)
        self.assertEqual(float(ornek["ALCA_PULSE_MIN_INTERVAL_SECONDS"]), 0.20)
        # Kullanılmayan ayar yeni kurulumlara yazılmaz.
        self.assertNotIn("ALCA_BOUNCE_SECONDS", ornek)


class KenarBelgesiTests(unittest.TestCase):
    """'both' her zaman rising gibi çalıştı; belge artık bunu söylüyor, kod değişmedi."""

    def test_both_rising_ile_ayni_seviyeyi_aktif_sayar(self):
        self.assertIs(pulse_active_level("rising"), True)
        self.assertIs(pulse_active_level("both"), True)
        self.assertIs(pulse_active_level("falling"), False)

    def test_both_tam_cevrimi_bir_kez_sayar_her_degisimi_degil(self):
        detector = PulseCycleDetector(
            active_level=pulse_active_level("both"),
            min_active_seconds=0.02,
            rearm_seconds=0.20,
            max_active_seconds=2.0,
            min_interval_seconds=0.20,
        )
        sonuclar = [
            detector.feed(deger, an)
            for deger, an in ((False, 0.0), (False, 0.3), (True, 0.31), (True, 0.34), (False, 0.50), (False, 0.71), (False, 1.5))
        ]
        kabul = [s for s in sonuclar if s and s.get("accepted")]
        self.assertEqual(len(kabul), 1, "iki değişimli tek çevrim tek vuruş olmalı")

    def test_eski_both_ayari_hala_kabul_edilir(self):
        with _ortam(ALCA_PULSE_EDGE="both"):
            self.assertEqual(load_config().pulse_edge, "both")

    def test_belgeler_eski_yanlis_aciklamayi_tasimaz(self):
        yanlislar = ("count every state change", "her 0/1 degisimini say", "her değişimi say")
        for dosya in ("alca-pi-agent.env.example", "install.sh", "README.md"):
            metin = (BURASI / dosya).read_text(encoding="utf-8")
            for yanlis in yanlislar:
                with self.subTest(dosya=dosya, yanlis=yanlis):
                    self.assertNotIn(yanlis, metin)

    def test_sihirbaz_both_onermez(self):
        metin = (BURASI / "install.sh").read_text(encoding="utf-8")
        satir = next(s for s in metin.splitlines() if 'ask_choice "Pulse kenari"' in s)
        self.assertNotIn("both", satir)


class CevrimZamaniTests(unittest.TestCase):
    def test_kabul_edilen_cevrim_baslangic_ve_bitisini_verir(self):
        detector = PulseCycleDetector(
            active_level=True, min_active_seconds=0.02, rearm_seconds=0.20,
            max_active_seconds=2.0, min_interval_seconds=0.20,
        )
        for deger, an in ((False, 0.0), (False, 0.3), (True, 0.31), (True, 0.34), (False, 0.50)):
            detector.feed(deger, an)
        sonuc = detector.feed(False, 0.71)
        self.assertTrue(sonuc["accepted"])
        self.assertAlmostEqual(sonuc["started_at"], 0.31)
        self.assertAlmostEqual(sonuc["ended_at"], 0.50)


class SurecKilidiTests(unittest.TestCase):
    """Aynı Pi'de iki ajan aynı makineyi iki kez sayar; ikincisi başlamamalı."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "durum" / "machine_events.sqlite3"

    def tearDown(self):
        self._tmp.cleanup()

    def test_kilit_kuyruk_dosyasinin_yaninda(self):
        kilit = acquire_single_instance_lock(self.db)
        self.addCleanup(kilit.close)
        self.assertEqual(lock_path_for(self.db).parent, self.db.parent)
        self.assertTrue(lock_path_for(self.db).exists())
        self.assertEqual(lock_path_for(self.db).read_text().strip(), str(os.getpid()))

    def test_ikinci_kopya_nedenini_yazip_cikar(self):
        kilit = acquire_single_instance_lock(self.db)
        self.addCleanup(kilit.close)
        with self.assertRaises(SystemExit) as ctx:
            acquire_single_instance_lock(self.db)
        mesaj = str(ctx.exception.code)
        self.assertIn("AJAN ZATEN CALISIYOR", mesaj)
        self.assertIn(str(os.getpid()), mesaj)
        self.assertIn("pgrep -af alca_pi_agent", mesaj)

    def test_ajan_durunca_kilit_kendiliginden_birakilir(self):
        acquire_single_instance_lock(self.db).close()
        acquire_single_instance_lock(self.db).close()  # dosya kaldı ama kilit yok

    def test_baska_surecteki_ajan_engeller_ve_olunce_birakir(self):
        # Gerçek durum: iki ayrı süreç. Çocuk süreç kilidi alır ve bekler.
        cocuk_kodu = (
            "import sys, types\n"
            "for ad, oz in (('requests', {'RequestException': Exception, 'Session': object}),"
            " ('gpiozero', {'DigitalInputDevice': object})):\n"
            "    m = types.ModuleType(ad); m.__dict__.update(oz); sys.modules.setdefault(ad, m)\n"
            f"sys.path.insert(0, {str(BURASI)!r})\n"
            "from pathlib import Path\n"
            "import alca_pi_agent\n"
            "kilit = alca_pi_agent.acquire_single_instance_lock(Path(sys.argv[1]))\n"
            "print('hazir', flush=True)\n"
            "sys.stdin.read()\n"
        )
        cocuk = subprocess.Popen(
            [sys.executable, "-c", cocuk_kodu, str(self.db)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(cocuk.stdout.readline().strip(), "hazir")
            with self.assertRaises(SystemExit) as ctx:
                acquire_single_instance_lock(self.db)
            self.assertIn(f"pid {cocuk.pid}", str(ctx.exception.code))
        finally:
            cocuk.stdin.close()
            cocuk.wait(timeout=10)
            cocuk.stdout.close()
        acquire_single_instance_lock(self.db).close()


class SaatTests(unittest.TestCase):
    """Pi'de pilli saat yok; kayıt, ölçüm anında saatin eşitlenip eşitlenmediğini taşır."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.isaret = Path(self._tmp.name) / "synchronized"

    def tearDown(self):
        self._tmp.cleanup()

    def _izleyici(self, cevap=None, komut=None):
        if komut is None:
            komut = (sys.executable, "-c", f"print({cevap!r})")
        return ClockSyncMonitor(marker=self.isaret, command=komut, interval_seconds=0.01)

    def test_timesyncd_isaret_dosyasi_varsa_eslenmis(self):
        self.isaret.touch()
        self.assertIs(self._izleyici(komut=("/yok/timedatectl",)).check(), True)

    def test_timedatectl_hayir_derse_eslenmemis(self):
        self.assertIs(self._izleyici("no").check(), False)

    def test_timedatectl_evet_derse_eslenmis(self):
        self.assertIs(self._izleyici("yes").check(), True)

    def test_sorulamazsa_bilinmiyor(self):
        self.assertIsNone(self._izleyici(komut=("/yok/timedatectl",)).check())
        self.assertIsNone(self._izleyici("anlamsiz").check())

    def test_bir_kez_eslenince_yapiskan(self):
        izleyici = self._izleyici("yes")
        self.assertIs(izleyici.check(), True)
        izleyici.command = (sys.executable, "-c", "print('no')")
        self.assertIs(izleyici.check(), True)

    def test_izleme_eslenince_durur(self):
        izleyici = self._izleyici("no")
        dur = threading.Event()
        is_parcacigi = threading.Thread(target=izleyici.run, args=(dur,), daemon=True)
        is_parcacigi.start()
        self.isaret.touch()
        is_parcacigi.join(timeout=5)
        self.assertFalse(is_parcacigi.is_alive())
        self.assertIs(izleyici.synced, True)
        dur.set()


class GonderimAlanlariTests(unittest.TestCase):
    """agent_version, sent_at, queued_at, attempts, clock_synced, queue_age_seconds."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "kuyruk.sqlite3"
        self.saat = [100.0]

    def tearDown(self):
        self._tmp.cleanup()

    def _kuyruk(self, acilis="acilis-1"):
        return PersistentQueue(self.db, boot_id=acilis, monotonic=lambda: self.saat[0])

    def test_gonderimde_surum_zaman_ve_deneme_eklenir(self):
        kuyruk = self._kuyruk()
        kuyruk.put({"idempotency_key": "K1", "timestamp": "2026-09-30T08:59:52+00:00"})
        self.saat[0] = 107.5
        oge = kuyruk.peek()
        simdi = datetime(2026, 9, 30, 9, 0, tzinfo=timezone.utc)
        govde = transport_payload(oge, now=simdi)

        self.assertEqual(govde["agent_version"], AGENT_VERSION)
        self.assertEqual(govde["sent_at"], simdi.isoformat())
        self.assertEqual(govde["attempts"], 1)
        self.assertEqual(govde["queued_at"], oge.queued_at)
        datetime.fromisoformat(govde["queued_at"])  # ISO biçiminde
        self.assertEqual(govde["queue_age_seconds"], 7.5)
        self.assertEqual(govde["idempotency_key"], "K1")
        self.assertEqual(govde["timestamp"], "2026-09-30T08:59:52+00:00")
        # Kuyruktaki ölçüm değişmez; gönderim bilgisi her denemede yeniden hesaplanır.
        self.assertNotIn("sent_at", kuyruk.peek().payload)

    def test_sunucunun_olay_zamani_anahtarlariyla_cakismaz(self):
        # Sunucu olay zamanını occurred_at > timestamp > time > created_at
        # sırasıyla okur (_machine_event_timestamp). Yeni alanlar bu adları
        # KULLANMAMALI; yoksa ölçüm anı yerine gönderim anı olay zamanı olurdu.
        kuyruk = self._kuyruk()
        enqueue_measurement(_config(), kuyruk, delta=1.0, clock_synced=True)
        govde = transport_payload(kuyruk.peek())
        self.assertFalse({"occurred_at", "time", "created_at"} & set(govde))

    def test_basarisiz_denemeden_sonra_attempts_artar(self):
        kuyruk = self._kuyruk()
        kuyruk.put({"idempotency_key": "K1"})
        kuyruk.fail(kuyruk.peek().row_id, "HTTP 500", retry_after_seconds=1)
        with sqlite3.connect(self.db) as conn:  # beklemeyi atla
            conn.execute("UPDATE events SET next_attempt_at = ''")
        self.assertEqual(transport_payload(kuyruk.peek())["attempts"], 2)

    def test_pi_yeniden_basladiysa_bekleme_suresi_gonderilmez(self):
        self._kuyruk("acilis-1").put({"idempotency_key": "K1"})
        self.saat[0] = 5.0  # yeni açılışta monoton saat baştan başlar
        oge = self._kuyruk("acilis-2").peek()
        self.assertIsNone(oge.queue_age_seconds)
        self.assertNotIn("queue_age_seconds", transport_payload(oge))

    def test_olcen_surum_olcum_aninda_kuyruga_yazilir(self):
        kuyruk = self._kuyruk()
        enqueue_measurement(_config(), kuyruk, delta=1.0)
        self.assertEqual(kuyruk.peek().payload["measured_by_version"], AGENT_VERSION)

    def test_gonderen_surum_olcen_surumden_ayri_kalir(self):
        # Pi internetsizken başka bir sürümün kuyruğa yazdığı ölçüm, güncellemeden
        # sonra bu ajanla gider: ölçen sürüm kayıttaki kalır, gönderen bu ajandır.
        kuyruk = self._kuyruk()
        kuyruk.put({"idempotency_key": "K1", "measured_by_version": "BASKA-SURUM"})
        govde = transport_payload(kuyruk.peek())
        self.assertEqual(govde["measured_by_version"], "BASKA-SURUM")
        self.assertEqual(govde["agent_version"], AGENT_VERSION)

    def test_istasyon_kodu_gonderim_anindaki_ayardan_gelir(self):
        # 01.12.2026 GIBEN: yanlış kodla kuyruğa giren kayıt, ayar düzeltilince kendiliğinden gider.
        kuyruk = self._kuyruk()
        enqueue_measurement(_config(station_code="GIBEN"), kuyruk, delta=1.0)
        oge = kuyruk.peek()
        self.assertEqual(oge.payload["station_code"], "GIBEN")
        self.assertNotIn("station_code", transport_payload(oge, config=_config(station_code="")))
        self.assertEqual(transport_payload(oge, config=_config(station_code="GIBEN-1"))["station_code"], "GIBEN-1")
        # Ayarsız çağrı (eski davranış) kaydı olduğu gibi gönderir; kuyruktaki kayıt değişmez.
        self.assertEqual(transport_payload(oge)["station_code"], "GIBEN")
        self.assertEqual(kuyruk.peek().payload["station_code"], "GIBEN")

    def test_olcum_kaydi_saat_durumunu_tasir(self):
        kuyruk = self._kuyruk()
        enqueue_measurement(_config(), kuyruk, delta=1.0, clock_synced=False)
        self.assertIs(kuyruk.peek().payload["clock_synced"], False)

    def test_saat_durumu_bilinmiyorsa_null_gider(self):
        kuyruk = self._kuyruk()
        enqueue_measurement(_config(), kuyruk, delta=1.0)
        payload = kuyruk.peek().payload
        self.assertIn("clock_synced", payload)
        self.assertIsNone(payload["clock_synced"])

    def test_gonderici_alanlari_yollar_ve_yerel_loga_yazar(self):
        kuyruk = self._kuyruk()
        enqueue_measurement(_config(), kuyruk, delta=1.0, clock_synced=True)
        dur = threading.Event()
        gonderilen = []

        class SahteOturum:
            def post(self, url, json, timeout):  # noqa: A002 (requests imzası)
                gonderilen.append(json)
                dur.set()
                return types.SimpleNamespace(status_code=201, text="{}", headers={})

        with mock.patch.object(alca_pi_agent.requests, "Session", SahteOturum):
            sender_loop(_config(), kuyruk, dur)

        self.assertEqual(len(gonderilen), 1)
        govde = gonderilen[0]
        for alan in ("agent_version", "measured_by_version", "sent_at", "queued_at", "attempts",
                     "clock_synced", "queue_age_seconds"):
            self.assertIn(alan, govde)
        self.assertEqual(govde["measured_by_version"], AGENT_VERSION)
        self.assertEqual(govde["attempts"], 1)
        self.assertIs(govde["clock_synced"], True)
        self.assertIsNone(kuyruk.peek(), "gönderilen kayıt kuyrukta kaldı")
        with sqlite3.connect(self.db) as conn:
            durum, yuk = conn.execute("SELECT status, payload FROM event_log ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(durum, "sent")
        self.assertEqual(json.loads(yuk)["attempts"], 1)


class AralikOnerisiTests(unittest.TestCase):
    """install.sh'nin 'en kısa gerçek çevrim' sorusu ve diagnose_gpio.py aynı kuralı kullanır."""

    ORNEKLER = {0: 0.20, 3.0: 1.5, 1.7: 0.85, 0.5: 0.25, 0.3: 0.20, 0.26: 0.20, 0.25: 0.12, 0.2: 0.1}

    def test_kural(self):
        for cevrim, beklenen in self.ORNEKLER.items():
            with self.subTest(cevrim=cevrim):
                self.assertAlmostEqual(min_interval_suggestion(cevrim), beklenen)

    def test_oneri_gercek_cevrimi_asla_asmaz(self):
        for yuzde in range(1, 1000):
            cevrim = yuzde / 100
            with self.subTest(cevrim=cevrim):
                self.assertLess(min_interval_suggestion(cevrim), cevrim)

    def test_install_sh_ayni_kurali_uygular(self):
        awk = shutil.which("awk")
        if not awk:
            self.skipTest("awk yok")
        metin = (BURASI / "install.sh").read_text(encoding="utf-8")
        eslesme = re.search(r"^ARALIK_ONERISI_AWK='(.*)'$", metin, re.MULTILINE)
        self.assertIsNotNone(eslesme, "install.sh içinde ARALIK_ONERISI_AWK bulunamadı")
        for cevrim in list(self.ORNEKLER)[1:] + [0.29, 0.45, 1.23, 2.5, 7.77, 12.0]:
            with self.subTest(cevrim=cevrim):
                cikti = subprocess.run(
                    [awk, "-v", f"c={cevrim}", eslesme.group(1)],
                    capture_output=True, text=True, check=True,
                ).stdout.strip()
                self.assertAlmostEqual(float(cikti), min_interval_suggestion(cevrim))


def _cevrimler(adet, *, aralik, aktif, bas=10.0):
    return [(bas + i * aralik, bas + i * aralik + aktif) for i in range(adet)]


# Ajanın öndeğerleri, diagnose_gpio'nun ayar sözlüğü biçiminde.
ONDEGER_AYAR = {"edge": "rising", "min_active": 0.02, "rearm": 0.20, "max_active": 10.0, "min_interval": 0.20}


def _kayit(sinyal, bitis, *, adim=0.002):
    """Sinyali ajan gibi ``adim`` aralıkla okur; yeniden oynatma kaydını döndürür."""
    kayit = diagnose_gpio.OrnekKaydi()
    for sira in range(int(round(bitis / adim)) + 1):
        an = sira * adim
        kayit.ekle(an, bool(sinyal(an)))
    return kayit.bitir()


def _cozumle(ornekler, ayar=ONDEGER_AYAR):
    """(özet, mevcut ayarla sayım, önerilen ayarla sayım) — diagnose_gpio.main'in yaptığı gibi."""
    ozet = diagnose_gpio.olcum_ozeti(diagnose_gpio.olcum_parcalari(ornekler, True))
    mevcut = diagnose_gpio.ajan_sayimi(ornekler, ayar)
    onerilen = None
    if ozet["oneri"]:
        onerilen = diagnose_gpio.ajan_sayimi(ornekler, diagnose_gpio.oneri_ayari(ayar, ozet["oneri"]))
    return ozet, mevcut, onerilen


def _ozet_metni(ozet, mevcut, onerilen, *, ayar=ONDEGER_AYAR, is_sayisi=None):
    return "\n".join(diagnose_gpio.ozet_satirlari(
        ozet, sure=60, ham_sayi=0, ajan_sayisi=mevcut, onerilen_sayi=onerilen, ayar=ayar, is_sayisi=is_sayisi,
    ))


def _acik_ayar_satirlari(metin):
    """Ayar dosyasına yapıştırılınca etkisi olacak (yorum olmayan) satırlar."""
    return [satir for satir in metin.splitlines() if satir.startswith("ALCA_PULSE_")]


def _kopmali_sinyal(an):
    # 3 sn'de bir gerçek iş: 0,30 sn aktif, ortasında 16 ms kopma (röle / limit
    # şalteri sıçraması). 1-62 sn arasında 21 iş.
    if an < 1.0:
        return False
    faz = (an - 1.0) % 3.0
    return faz < 0.14 or 0.156 <= faz < 0.30


PARAZITLER = (2.0, 7.3, 13.1, 19.9, 26.4)


def _parazitli_sinyal(an):
    # Önce makine kapalı: 8 ms'lik 5 parazit. 30. sn'den sonra 3 sn'de bir 0,30
    # sn'lik gerçek iş; 30-89 sn arasında 20 iş.
    if any(bas <= an < bas + 0.008 for bas in PARAZITLER):
        return True
    return an >= 30.0 and (an - 30.0) % 3.0 < 0.30


def _cift_vurus_sinyali(an):
    # Her 6 sn'de İKİ gerçek vuruş: 0,30 sn aktif, 0,30 sn boş, 0,30 sn aktif.
    # 1-91 sn arasında 30 iş. Aradaki boşluk kısa ama sinyal kadar uzun: kopma değil.
    if an < 1.0:
        return False
    faz = (an - 1.0) % 6.0
    return faz < 0.3 or 0.6 <= faz < 0.9


def _hizli_sinyal(an):
    # 0,2 sn'de bir 0,05 sn aktif: öndeğer süzgeci (REARM 0,20) hiçbirini saymaz.
    return an > 0.5 and (an % 0.2) < 0.05


def _olaylardan(olaylar):
    """(başı, sonu) aktif aralıklarından sinyal; çok olayda da hızlı."""
    olaylar = sorted(olaylar)
    baslar = [bas for bas, _ in olaylar]

    def sinyal(an):
        sira = bisect.bisect_right(baslar, an) - 1
        return sira >= 0 and an < olaylar[sira][1]

    return sinyal


def _partili(aktif, bos, parti, parti_sayisi, duraklama, bas=1.0):
    """Partiler hâlinde çalışan makine: partide ``parti`` iş (aktif + boş), partiler
    arasında ``duraklama`` (sac yükleme). Döner: (sinyal, bitiş, gerçek iş)."""
    olaylar, an = [], bas
    for _ in range(parti_sayisi):
        for _ in range(parti):
            olaylar.append((an, an + aktif))
            an += aktif + bos
        an += duraklama
    return _olaylardan(olaylar), an + 1.0, parti * parti_sayisi


def _kisa_darbe(uzun_basislar, adet=25):
    """Kısa darbeli sensör: 2 sn'de bir 0,05 sn; ``uzun_basislar`` sıradaki işlerde
    operatör pedalı 0,6 sn tutmuş. Döner: (sinyal, bitiş, gerçek iş)."""
    olaylar = [(1.0 + 2.0 * i, 1.0 + 2.0 * i + (0.6 if i in uzun_basislar else 0.05)) for i in range(adet)]
    return _olaylardan(olaylar), 2.0 * adet + 2.0, adet


class OlcumOnerisiTests(unittest.TestCase):
    """diagnose_gpio.py: ayar makine türüne göre değil, ölçülen sinyale göre önerilir."""

    def test_az_cevrimde_oneri_yok(self):
        ozet = diagnose_gpio.olcum_ozeti(_cevrimler(diagnose_gpio.EN_AZ_CEVRIM - 1, aralik=3.0, aktif=0.3))
        self.assertEqual(ozet["cevrim"], diagnose_gpio.EN_AZ_CEVRIM - 1)
        self.assertIsNone(ozet["oneri"])
        metin = "\n".join(diagnose_gpio.ozet_satirlari(
            ozet, sure=30, ham_sayi=9, ajan_sayisi=9, onerilen_sayi=None, ayar=ONDEGER_AYAR,
        ))
        self.assertIn(f"en az {diagnose_gpio.EN_AZ_CEVRIM}", metin)
        self.assertNotIn("ONERILEN AYARLAR", metin)

    def test_oneri_olcumden_hesaplanir(self):
        ozet = diagnose_gpio.olcum_ozeti(_cevrimler(20, aralik=3.0, aktif=0.3))
        self.assertAlmostEqual(ozet["aralik"][0], 3.0)
        self.assertFalse(ozet["hizli"])
        oneri = ozet["oneri"]
        self.assertAlmostEqual(oneri["ALCA_PULSE_MIN_ACTIVE_SECONDS"], 0.15)
        self.assertAlmostEqual(oneri["ALCA_PULSE_REARM_SECONDS"], 0.50)  # 2,7/2 -> en çok 0,50
        self.assertAlmostEqual(oneri["ALCA_PULSE_MAX_ACTIVE_SECONDS"], 10.0)
        self.assertAlmostEqual(oneri["ALCA_PULSE_MIN_INTERVAL_SECONDS"], 1.5)

    def test_hizli_makinede_oneri_cevrimi_asmaz_ve_uyarir(self):
        ozet = diagnose_gpio.olcum_ozeti(_cevrimler(20, aralik=0.2, aktif=0.05))
        self.assertTrue(ozet["hizli"])
        self.assertLess(ozet["oneri"]["ALCA_PULSE_MIN_INTERVAL_SECONDS"], 0.2)
        self.assertLess(ozet["oneri"]["ALCA_PULSE_REARM_SECONDS"], 0.15)

    def test_olcum_suzgeci_sicramayi_cevrim_saymaz(self):
        # 1 ms örneklemeli yapay sinyal: 3 sn'de bir 0,3 sn aktif; her aktifin
        # başında 2 ms'lik kontak sıçraması. Ölçüm 12 gerçek çevrim görmeli.
        def sinyal(an):
            faz = (an - 1.0) % 3.0 if an >= 1.0 else None
            return faz is not None and (faz < 0.3) and not (0.001 <= faz < 0.003)

        parcalar = diagnose_gpio.olcum_parcalari(_kayit(sinyal, 37.0, adim=0.001), True)
        self.assertEqual(len(parcalar), 12)
        ozet = diagnose_gpio.olcum_ozeti(parcalar)
        self.assertEqual(ozet["cevrim"], 12)
        self.assertAlmostEqual(ozet["aralik"][0], 3.0, places=2)

    def test_ayar_dosyasi_okunur(self):
        with tempfile.TemporaryDirectory() as klasor:
            yol = Path(klasor) / "alca-pi-agent.env"
            yol.write_text('# yorum\n\nALCA_GPIO_BCM=17\nALCA_NOTE="GPIO17 deneme"\nALCA_LINE_ID=\n', encoding="utf-8")
            self.assertEqual(
                diagnose_gpio.ayar_dosyasini_oku(yol),
                {"ALCA_GPIO_BCM": "17", "ALCA_NOTE": "GPIO17 deneme", "ALCA_LINE_ID": ""},
            )
            self.assertIsNone(diagnose_gpio.ayar_dosyasini_oku(Path(klasor) / "yok.env"))

    def test_komut_satiri_dosyayi_ezer_dosya_ondegeri(self):
        args = argparse.Namespace(pin=None, pull_up=None, edge=None, min_active=0.1, rearm=None,
                                  max_active=None, min_interval=None)
        dosya = {"ALCA_GPIO_BCM": "17", "ALCA_PULL_UP": "true", "ALCA_PULSE_EDGE": "falling",
                 "ALCA_PULSE_MIN_ACTIVE_SECONDS": "0.05", "ALCA_PULSE_REARM_SECONDS": "0.5"}
        ayar = diagnose_gpio.ayarlari_belirle(args, dosya)
        self.assertEqual(
            ayar,
            {"pin": 17, "pull_up": True, "edge": "falling", "min_active": 0.1, "rearm": 0.5,
             "max_active": 10.0, "min_interval": 0.20, "capture": 0.0},
        )
        # Dosya okunamadıysa ajanın öndeğerleri (pin: fiziksel 13 = GPIO27).
        bos = argparse.Namespace(pin=None, pull_up=None, edge=None, min_active=None, rearm=None,
                                 max_active=None, min_interval=None)
        self.assertEqual(
            diagnose_gpio.ayarlari_belirle(bos, None),
            {"pin": 27, "pull_up": False, "edge": "rising", "min_active": 0.02, "rearm": 0.20,
             "max_active": 10.0, "min_interval": 0.20, "capture": 0.0},
        )


class SaglamOneriTests(unittest.TestCase):
    """diagnose_gpio.py önerisi tek aykırı değere değil sağlam istatistiğe dayanır.

    Faz A-3 doğrulayıcı bulgusu: eski öneri en kısa değerlere bakıyordu. Çevrimin
    ortasındaki 16 ms'lik kopma REARM'ı 0,01'e, makine kapalıyken gelen 8 ms'lik
    parazit MIN_ACTIVE'i 0,005'e indiriyordu; "aynen yapıştır" denen bu ayarlarla
    ajan her işi iki kez ya da parazitleri de sayıyordu. Doğru sayan ajan da
    "ölçümden farklı" diye uyarılıyordu.
    """

    def test_cevrim_icindeki_kisa_kopma_cift_vurus_yaptirmaz(self):
        ornekler = _kayit(_kopmali_sinyal, 62.0)
        self.assertEqual(len(diagnose_gpio.olcum_parcalari(ornekler, True)), 42)  # ham parçalar
        ozet, mevcut, onerilen = _cozumle(ornekler)
        self.assertEqual(ozet["cevrim"], 21)
        self.assertEqual(ozet["kopma"][0], 21)
        self.assertEqual(mevcut, 21)
        self.assertEqual(onerilen, 21, "önerilen ayarla ajan işleri iki kez saymamalı")
        self.assertEqual(diagnose_gpio.gevseten_oneriler(ozet["oneri"], ONDEGER_AYAR), {})
        self.assertAlmostEqual(ozet["oneri"]["ALCA_PULSE_REARM_SECONDS"], 0.50)
        self.assertAlmostEqual(ozet["oneri"]["ALCA_PULSE_MIN_INTERVAL_SECONDS"], 1.5)
        # Ajan aktifliğin KESİNTİSİZ sürmesini ister: öneri toplam 0,30'dan değil
        # en uzun kesintisiz parçadan (0,144) gelir; yoksa ajan hiçbirini saymazdı.
        self.assertLess(ozet["oneri"]["ALCA_PULSE_MIN_ACTIVE_SECONDS"], 0.14)
        metin = _ozet_metni(ozet, mevcut, onerilen)
        self.assertNotIn("farkli", metin)
        self.assertIn("olcumle ayni (21)", metin)
        # İş sayısı yokken "aynen yapıştır" denmez, kontrol için iş sayısı istenir.
        self.assertNotIn("AYNEN", metin)
        self.assertIn("Kontrol icin is sayisini girin", metin)
        self.assertEqual(_acik_ayar_satirlari(metin), [])
        metin = _ozet_metni(ozet, mevcut, onerilen, is_sayisi=21)
        self.assertIn("AYNEN", metin)
        self.assertEqual(len(_acik_ayar_satirlari(metin)), 4)

    def test_makine_kapaliyken_gelen_parazit_oneriyi_gevsetmez(self):
        ozet, mevcut, onerilen = _cozumle(_kayit(_parazitli_sinyal, 89.0))
        self.assertEqual(ozet["cevrim"], 20)
        self.assertEqual(ozet["parazit"][0], 5)
        self.assertEqual((mevcut, onerilen), (20, 20))
        self.assertGreaterEqual(ozet["oneri"]["ALCA_PULSE_MIN_ACTIVE_SECONDS"], 0.02)
        self.assertEqual(diagnose_gpio.gevseten_oneriler(ozet["oneri"], ONDEGER_AYAR), {})
        self.assertNotIn("farkli", _ozet_metni(ozet, mevcut, onerilen))

    def test_tek_aykiri_aralik_oneriyi_belirlemez(self):
        # 20 düzenli iş (3 sn) ve bir çift basma: tek bir 0,9 sn'lik aralık.
        parcalar = sorted(_cevrimler(20, aralik=3.0, aktif=0.3) + [(25.9, 26.2)])
        ozet = diagnose_gpio.olcum_ozeti(parcalar)
        self.assertEqual(ozet["cevrim"], 21)
        self.assertAlmostEqual(ozet["oneri"]["ALCA_PULSE_MIN_INTERVAL_SECONDS"], 1.5)
        self.assertAlmostEqual(ozet["oneri"]["ALCA_PULSE_REARM_SECONDS"], 0.50)

    def test_alt_yuzdelik_en_kucugu_hic_tek_basina_kullanmaz(self):
        self.assertEqual(diagnose_gpio.alt_yuzdelik([0.01] + [3.0] * 9), 3.0)
        self.assertEqual(diagnose_gpio.alt_yuzdelik([0.01, 0.02] + [3.0] * 18), 3.0)
        self.assertEqual(diagnose_gpio.alt_yuzdelik([0.5]), 0.5)

    def test_suregen_dagilimda_hicbir_sey_ayiklanmaz(self):
        # Operatör temposu: süreler sürekli dağılır, kısa küme yoktur.
        self.assertIsNone(diagnose_gpio.kisa_kume_esigi([2.1, 2.5, 3.0, 4.2, 6.0, 9.5, 14.0, 30.0], 0.5))
        self.assertIsNone(diagnose_gpio.kisa_kume_esigi([0.2, 0.25, 0.3, 0.45, 0.6, 0.8, 1.0], 0.1))
        # Belirgin uçurum ama kısa taraf üst sınırın üstünde: ayıklanmaz.
        self.assertIsNone(diagnose_gpio.kisa_kume_esigi([0.6, 0.6, 5.0, 5.0], 0.5))
        self.assertAlmostEqual(diagnose_gpio.kisa_kume_esigi([0.016, 0.02] + [2.7] * 5, 0.5), 0.02)
        # Uzun tarafta KUME_EN_AZ'dan az değer: bir-iki uzun değer ayrımı belirleyemez.
        self.assertIsNone(diagnose_gpio.kisa_kume_esigi([0.016, 0.02, 2.7, 2.7], 0.5))

    def test_bosluk_sinyal_kadar_uzunsa_kopma_sayilmaz(self):
        # 0,3 sn arayla iki GERÇEK vuruş: boşluk kısa kümede ama kestiği sinyal
        # (0,3 sn) kadar uzun. Kopma, kestiği sinyalden en az KUME_ORANI kat kısadır.
        ozet, mevcut, onerilen = _cozumle(_kayit(_cift_vurus_sinyali, 91.0))
        self.assertEqual((ozet["cevrim"], ozet["kopma"][0], mevcut, onerilen), (30, 0, 30, 30))

    def test_is_sayisi_olmadan_hicbir_oneri_yapistirilmaz(self):
        # Belirsiz makine: 0,5 sn aktif, 0,1 sn boş, 0,5 sn aktif, 6 sn'de bir; her
        # vuruş gerçek iş (30). Sinyal boşluğun 5 katı: kopmadan ayırt edilemez.
        # Ölçüm de ajan da öneri de 15 der; aynı sayıyı bulmaları doğru saydıklarını
        # göstermez. Yalnız gerçek iş sayısı ayırır.
        olaylar = []
        for sira in range(15):
            bas = 1.0 + 6.0 * sira
            olaylar += [(bas, bas + 0.5), (bas + 0.6, bas + 1.1)]
        ozet, mevcut, onerilen = _cozumle(_kayit(_olaylardan(olaylar), 92.0))
        self.assertEqual((ozet["cevrim"], mevcut, onerilen), (15, 15, 15))
        metin = _ozet_metni(ozet, mevcut, onerilen)
        self.assertIn("olcumle ayni (15)", metin)
        self.assertIn("dogru saydigi bilinmiyor", metin)
        self.assertIn("Kontrol icin is sayisini girin", metin)
        self.assertIn("DOGRUDAN GIRMEYIN", metin)
        self.assertNotIn("AYNEN", metin)
        self.assertEqual(_acik_ayar_satirlari(metin), [])
        metin = _ozet_metni(ozet, mevcut, onerilen, is_sayisi=30)
        self.assertIn("Ajan MEVCUT ayarla 15 sayiyor: 15 EKSIK", metin)
        self.assertIn("ayiklanan kisa kopma/parazit bu makinede gercek is olabilir", metin)
        self.assertEqual(_acik_ayar_satirlari(metin), [])

    def test_gevseten_oneri_ancak_gercek_is_sayisiyla_yapistirilir(self):
        ozet, mevcut, onerilen = _cozumle(_kayit(_hizli_sinyal, 6.0))
        self.assertEqual(mevcut, 0)
        self.assertEqual(onerilen, ozet["cevrim"])
        gevsek = diagnose_gpio.gevseten_oneriler(ozet["oneri"], ONDEGER_AYAR)
        self.assertIn("ALCA_PULSE_REARM_SECONDS", gevsek)
        metin = _ozet_metni(ozet, mevcut, onerilen)
        self.assertIn("DOGRUDAN GIRMEYIN", metin)
        self.assertIn("GEVSETIR", metin)
        self.assertEqual(_acik_ayar_satirlari(metin), [])
        # Gerçek iş sayısı ajanın işleri kaçırdığını ve önerinin doğru saydığını gösterirse girilir.
        metin = _ozet_metni(ozet, mevcut, onerilen, is_sayisi=ozet["cevrim"])
        self.assertIn("AYNEN", metin)
        self.assertIn("ALCA_PULSE_REARM_SECONDS=0.07", _acik_ayar_satirlari(metin))

    def test_ajan_farkli_sayinca_hatali_ilan_edilmez(self):
        ozet = diagnose_gpio.olcum_ozeti(_cevrimler(20, aralik=3.0, aktif=0.3))
        metin = _ozet_metni(ozet, 23, 20)
        self.assertIn("farkli", metin)
        self.assertIn("--is-sayisi", metin)
        self.assertNotIn("hatali", metin.lower())
        self.assertNotIn("UYARI: ajan", metin)
        # Gerçek iş sayısı verilince karar kesin.
        self.assertIn("Ajan MEVCUT ayarla 23 sayiyor: 3 FAZLA", _ozet_metni(ozet, 23, 20, is_sayisi=20))
        self.assertIn("Ajan MEVCUT ayarla DOGRU sayiyor (20)", _ozet_metni(ozet, 20, 20, is_sayisi=20))

    def test_makine_kapali_denemesinde_oneri_yok(self):
        rastgele = random.Random(1)
        durum = {"deger": False}

        def yuzen_giris(_an):
            if rastgele.random() < 0.01:
                durum["deger"] = not durum["deger"]
            return durum["deger"]

        ozet, mevcut, onerilen = _cozumle(_kayit(yuzen_giris, 120.0))
        self.assertGreater(mevcut, 0)
        metin = _ozet_metni(ozet, mevcut, onerilen, is_sayisi=0)
        self.assertIn(f"{mevcut} FAZLA", metin)
        self.assertIn("ayar onerilmez", metin)
        self.assertNotIn("ONERILEN", metin)
        self.assertIn("Kablolama kontrol listesi", metin)

    def test_kayit_butun_orneklerle_ayni_sonucu_verir(self):
        # Yeniden oynatma kaydı yalnız değişimleri ve hemen öncesini tutar; süzgeç
        # sonucu bütün örneklerle birebir aynı olmalı (önerilen ayar sayımı buna dayanır).
        rastgele = random.Random(3)
        durum = {"deger": False}
        tum = []
        for sira in range(60000):
            if rastgele.random() < 0.004:
                durum["deger"] = not durum["deger"]
            tum.append((sira * 0.002, durum["deger"]))
        kayit = diagnose_gpio.OrnekKaydi()
        for an, deger in tum:
            kayit.ekle(an, deger)
        ozet_kayit = kayit.bitir()
        self.assertLess(len(ozet_kayit), len(tum) // 10)
        self.assertEqual(diagnose_gpio.olcum_parcalari(ozet_kayit, True), diagnose_gpio.olcum_parcalari(tum, True))
        for ayar in (ONDEGER_AYAR, dict(ONDEGER_AYAR, rearm=0.05, min_active=0.01, min_interval=0.1),
                     dict(ONDEGER_AYAR, rearm=0.5, min_active=0.15, max_active=0.4, min_interval=1.5)):
            with self.subTest(ayar=ayar):
                self.assertEqual(diagnose_gpio.ajan_sayimi(ozet_kayit, ayar), diagnose_gpio.ajan_sayimi(tum, ayar))

    def test_kayit_siniri_asilinca_durur_ve_oneri_verilmez(self):
        kayit = diagnose_gpio.OrnekKaydi(sinir=10)
        for sira in range(100):
            kayit.ekle(sira * 0.002, sira % 2 == 0)
        self.assertTrue(kayit.kesildi)
        self.assertLessEqual(len(kayit.bitir()), 10)
        ozet = diagnose_gpio.olcum_ozeti(_cevrimler(20, aralik=3.0, aktif=0.3))
        metin = "\n".join(diagnose_gpio.ozet_satirlari(
            ozet, sure=60, ham_sayi=50, ajan_sayisi=5, onerilen_sayi=None, ayar=ONDEGER_AYAR, kesildi=True,
        ))
        self.assertIn("kablolama sorunu", metin)
        self.assertNotIn("ONERILEN", metin)

    def test_uctan_uca_sahte_pinle_dogru_sayan_ajan_uyarilmaz(self):
        # Doğrulayıcının deneyi, main() ile: sahte pin ve sanal saat.
        saat = [0.0]
        bitis = 62.0

        class SahtePin:
            def __init__(self, *args, **kwargs):
                pass

            @property
            def value(self):
                return int(_kopmali_sinyal(saat[0]))

        class SahteZaman:
            @staticmethod
            def monotonic():
                return saat[0]

            @staticmethod
            def sleep(sure):
                saat[0] = round(saat[0] + sure, 6)
                if saat[0] > bitis:
                    raise KeyboardInterrupt

        argv = ["diagnose_gpio.py", "--ayar-dosyasi", "/yok/alca-pi-agent.env", "--is-sayisi", "21"]
        cikti = io.StringIO()
        with mock.patch.object(diagnose_gpio, "DigitalInputDevice", SahtePin), \
                mock.patch.object(diagnose_gpio, "time", SahteZaman), \
                mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(cikti):
            self.assertEqual(diagnose_gpio.main(), 0)
        metin = cikti.getvalue()
        ozet = metin[metin.index("--- OZET"):]
        self.assertIn("Olculen gercek cevrim: 21", ozet)
        self.assertIn("Ajan MEVCUT ayarla DOGRU sayiyor (21)", ozet)
        self.assertIn("Ajan ONERILEN ayarla DOGRU sayiyor (21)", ozet)
        self.assertIn("AYNEN", ozet)
        self.assertNotIn("farkli", ozet)
        self.assertEqual(metin.count("AJAN SAYARDI"), 21)
        # Önerilen satırlar ajanın kendi ayar okuyucusuyla okunabilmeli.
        with _ortam(**dict(satir.split("=", 1) for satir in _acik_ayar_satirlari(ozet))):
            config = load_config()
        self.assertAlmostEqual(config.pulse_rearm_seconds, 0.5)


class DagilimAyiklamaTests(unittest.TestCase):
    """Kopma ve parazit ayıklaması tek bir aykırı değere değil DAĞILIMA dayanır.

    FixA3-pi doğrulayıcı bulgusu: eski kural sıralı değerlerde yalnız yan yana iki
    değerin oranına bakıyordu. Hızlı makinede tek bir duraklama bütün gerçek işleri
    "kopma" diye birleştiriyor, kısa darbeli sensörde tek bir uzun basış bütün
    gerçek darbeleri "parazit" yapıyordu. İş sayısı girilmediğinde de eksik sayan
    ajan onaylanıp "AYNEN yapıştırılabilir" deniyordu.
    """

    def test_tek_duraklama_hizli_makinenin_islerini_kopma_yapmaz(self):
        # 0,1 sn aktif, 0,4 sn boş; 10'luk 4 parti arasında 3 sn duraklama. Ajan doğru sayar.
        for parti, parti_sayisi in ((10, 4), (20, 2), (10, 10)):
            with self.subTest(parti=parti, parti_sayisi=parti_sayisi):
                sinyal, bitis, gercek = _partili(0.10, 0.40, parti, parti_sayisi, 3.0)
                ozet, mevcut, onerilen = _cozumle(_kayit(sinyal, bitis))
                self.assertEqual((ozet["cevrim"], ozet["kopma"][0]), (gercek, 0))
                self.assertEqual((mevcut, onerilen), (gercek, gercek))
                self.assertAlmostEqual(ozet["aktif"][2], 0.10, places=2)  # birleşmiş "4,6 sn" yok
                self.assertIsNotNone(ozet["oneri"])

    def test_sinyal_bosluktan_uzun_hizli_makinede_de_birlesmez(self):
        # 0,3 sn aktif, 0,1 sn boş, 10'luk 6 parti: boşluk hem kısa kümede hem
        # sinyalden kısa, ama sinyalin 1/KUME_ORANI'sından uzun: kopma değil.
        sinyal, bitis, gercek = _partili(0.30, 0.10, 10, 6, 3.0)
        ozet, _, _ = _cozumle(_kayit(sinyal, bitis))
        self.assertEqual((ozet["cevrim"], ozet["kopma"][0]), (gercek, 0))

    def test_eksik_sayan_hizli_makine_is_sayisi_olmadan_onaylanmaz(self):
        # 0,05 sn aktif, 0,15 sn boş (öndeğer REARM 0,20 boşluktan uzun), 10'luk 12 parti.
        sinyal, bitis, gercek = _partili(0.05, 0.15, 10, 12, 3.0)
        ozet, mevcut, onerilen = _cozumle(_kayit(sinyal, bitis))
        self.assertEqual((gercek, ozet["cevrim"], mevcut, onerilen), (120, 120, 12, 120))
        self.assertTrue(ozet["hizli"])
        metin = _ozet_metni(ozet, mevcut, onerilen)
        self.assertIn("farkli", metin)
        self.assertIn("makine cok hizli", metin)
        self.assertIn("Kontrol icin is sayisini girin", metin)
        self.assertNotIn("AYNEN", metin)
        self.assertEqual(_acik_ayar_satirlari(metin), [])
        metin = _ozet_metni(ozet, mevcut, onerilen, is_sayisi=120)
        self.assertIn("Ajan MEVCUT ayarla 12 sayiyor: 108 EKSIK", metin)
        self.assertIn("AYNEN", metin)
        self.assertIn("ALCA_PULSE_REARM_SECONDS=0.07", _acik_ayar_satirlari(metin))

    def test_kisa_darbede_uzun_basis_gercek_darbeleri_parazit_yapmaz(self):
        for uzunlar in ({12}, {3, 9, 15, 21}):
            with self.subTest(uzun_basis=len(uzunlar)):
                sinyal, bitis, gercek = _kisa_darbe(uzunlar)
                ozet, mevcut, onerilen = _cozumle(_kayit(sinyal, bitis))
                self.assertEqual((ozet["cevrim"], ozet["parazit"][0]), (gercek, 0))
                self.assertEqual((mevcut, onerilen), (gercek, gercek))
                metin = _ozet_metni(ozet, mevcut, onerilen, is_sayisi=gercek)
                self.assertIn("AYNEN", metin)
                self.assertNotIn("kisa parazit", metin)

    def test_parazit_isten_kalabaliksa_ayiklanmaz_kablo_gosterilir(self):
        # İş başına iki kısa parazit (motor kalkışı gibi): parazit gerçek işten
        # kalabalık. Hangisinin gerçek olduğunu dağılım söyleyemez; ayıklanmaz.
        olaylar = []
        for sira in range(20):
            bas = 1.0 + 3.0 * sira
            olaylar += [(bas, bas + 0.3), (bas + 1.2, bas + 1.212), (bas + 2.0, bas + 2.009)]
        ozet, mevcut, onerilen = _cozumle(_kayit(_olaylardan(olaylar), 62.0))
        self.assertEqual((ozet["cevrim"], ozet["parazit"][0], mevcut), (60, 0, 20))
        metin = _ozet_metni(ozet, mevcut, onerilen, is_sayisi=20)
        self.assertIn("Ajan MEVCUT ayarla DOGRU sayiyor (20)", metin)
        self.assertIn("isten bagimsiz sinyal (parazit) var", metin)
        self.assertEqual(_acik_ayar_satirlari(metin), [])

    def test_kontak_cirpmasi_ana_sinyalle_tek_cevrimdir(self):
        # Bırakışta ya da basışta 3 kez 10 ms açık / 12 ms kapalı çırpma: çok kısa
        # parçalar ve boşluklar ana sinyale (0,25 sn) göre kısadır, tek çevrim olur.
        for yer in ("birakista", "basista"):
            olaylar = []
            for sira in range(20):
                bas = 1.0 + 2.0 * sira
                if yer == "birakista":
                    olaylar.append((bas, bas + 0.25))
                    olaylar += [(bas + 0.262 + 0.022 * k, bas + 0.272 + 0.022 * k) for k in range(3)]
                else:
                    olaylar += [(bas + 0.022 * k, bas + 0.010 + 0.022 * k) for k in range(3)]
                    olaylar.append((bas + 0.066, bas + 0.33))
            with self.subTest(yer=yer):
                ornekler = _kayit(_olaylardan(olaylar), 42.0)
                self.assertEqual(len(diagnose_gpio.olcum_parcalari(ornekler, True)), 80)
                ozet, mevcut, onerilen = _cozumle(ornekler)
                self.assertEqual((ozet["cevrim"], ozet["kopma"][0], ozet["parazit"][0]), (20, 60, 0))
                self.assertEqual((mevcut, onerilen), (20, 20))

    def test_tek_uzun_deger_kumeyi_belirleyemez(self):
        esik = diagnose_gpio.kisa_kume_esigi
        # Hızlı makine: 36 gerçek boşluk (0,4) ve 3 duraklama (3,4).
        self.assertIsNone(esik([0.4] * 36 + [3.4] * 3, diagnose_gpio.KOPMA_UST_SN))
        # Kısa darbe: 24 gerçek darbe (0,05) ve 1-4 uzun basış (0,6).
        for uzun in (1, 4):
            with self.subTest(uzun=uzun):
                self.assertIsNone(esik([0.05] * 24 + [0.6] * uzun, diagnose_gpio.PARAZIT_UST_SN, azinlik=True))
        # Uzun küme kalabalık ama kısa küme ondan kalabalık: parazit sayılmaz.
        self.assertIsNone(esik([0.008] * 21 + [0.3] * 20, diagnose_gpio.PARAZIT_UST_SN, azinlik=True))
        self.assertAlmostEqual(esik([0.008] * 5 + [0.3] * 20, diagnose_gpio.PARAZIT_UST_SN, azinlik=True), 0.008)
        # İki küme arasındaki tek ara değer ayrımı bozamaz: gerçek kümenin alt %10'una
        # bakılır, en kısa değerine değil.
        self.assertAlmostEqual(esik([0.016] * 20 + [0.05] + [2.7] * 19, diagnose_gpio.KOPMA_UST_SN), 0.05)
        self.assertAlmostEqual(esik([0.008] * 5 + [0.02] + [0.3] * 19, diagnose_gpio.PARAZIT_UST_SN, azinlik=True), 0.02)

    def test_is_sayisi_girilmezse_aynen_denmez(self):
        ozet = diagnose_gpio.olcum_ozeti(_cevrimler(20, aralik=3.0, aktif=0.3))
        metin = _ozet_metni(ozet, 20, 20)
        self.assertNotIn("AYNEN", metin)
        self.assertIn("Kontrol icin is sayisini girin", metin)
        self.assertEqual(_acik_ayar_satirlari(metin), [])
        self.assertNotIn("install.sh 'en kisa gercek cevrim' sorusunun cevabi", metin)
        metin = _ozet_metni(ozet, 20, 20, is_sayisi=20)
        self.assertIn("AYNEN", metin)
        self.assertEqual(len(_acik_ayar_satirlari(metin)), 4)


class KayitSekliTests(unittest.TestCase):
    """Kaydın şekli: sunucu 'hangi ajan ölçtü?' kararını buna dayandırır (README
    "Kaydı hangi ajan ölçtü?").

    FixA3-pi doğrulayıcı bulgusu: "'pulse' alanı yoksa 391b844 öncesi ajan"
    kuralı süre modundaki cihazları yanlış sınıflıyordu; süre kaydında 'pulse'
    alanı hiçbir sürümde yoktur. Kural ``counter.mode == 'pulse'`` ile sınırlıdır.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.saat = [0.0]

    def tearDown(self):
        self._tmp.cleanup()

    def _olc(self, config, sinyal, bitis):
        saat = self.saat

        class SahtePin:
            def __init__(self, *args, **kwargs):
                pass

            @property
            def value(self):
                return int(sinyal(saat[0]))

        class SahteZaman:
            @staticmethod
            def monotonic():
                return saat[0]

        class SanalDurdurma:
            def is_set(self):
                return saat[0] >= bitis

            def wait(self, sure):
                saat[0] = round(saat[0] + sure, 6)
                return self.is_set()

        kuyruk = PersistentQueue(Path(self._tmp.name) / f"{config.measurement_mode}.sqlite3",
                                 boot_id="test", monotonic=lambda: saat[0])
        calistir = alca_pi_agent.run_pulse_mode if config.measurement_mode == "pulse" else alca_pi_agent.run_duration_mode
        with mock.patch.object(alca_pi_agent, "DigitalInputDevice", SahtePin), \
                mock.patch.object(alca_pi_agent, "time", SahteZaman), \
                contextlib.redirect_stdout(io.StringIO()):
            calistir(config, kuyruk, SanalDurdurma())
        with sqlite3.connect(kuyruk.db_path) as conn:
            return [json.loads(satir[0]) for satir in conn.execute("SELECT payload FROM events ORDER BY id")]

    def test_pulse_alani_yalniz_vurus_kaydinda_mod_her_kayitta(self):
        # Üç çevrim: 1 sn'de bir 0,3 sn aktif.
        def sinyal(an):
            return 1.0 <= an < 4.0 and (an - 1.0) % 1.0 < 0.3

        vurus = self._olc(Config(crm_url="https://ornek.test", device_token="test"), sinyal, 5.0)
        self.saat[0] = 0.0
        sure = self._olc(
            Config(crm_url="https://ornek.test", device_token="test", measurement_mode="duration",
                   poll_interval_seconds=0.01, duration_dropout_grace_seconds=0.2),
            sinyal, 5.0,
        )
        self.assertEqual(len(vurus), 3)
        self.assertEqual(len(sure), 3)
        for kayit in vurus:
            self.assertEqual(kayit["counter"]["mode"], "pulse")
            self.assertIn("pulse", kayit)
            self.assertEqual(kayit["measured_by_version"], AGENT_VERSION)
        for kayit in sure:
            # Süre kaydında 'pulse' alanı yoktur: yokluğu burada eski ajan demek DEĞİLDİR.
            self.assertEqual(kayit["counter"]["mode"], "duration")
            self.assertNotIn("pulse", kayit)
            self.assertIs(kayit["duration"]["validated_cycle"], True)
            self.assertEqual(kayit["measured_by_version"], AGENT_VERSION)

    def test_belgedeki_eski_ajan_kurali_olcum_moduna_bagli(self):
        metin = (BURASI / "README.md").read_text(encoding="utf-8")
        self.assertIn("### Kaydı hangi ajan ölçtü?", metin)
        bolum = metin.split("### Kaydı hangi ajan ölçtü?", 1)[1].split("\n## ", 1)[0]
        for gerekli in ("`counter.mode`", "`pulse` alanı hiçbir sürümde", "391b844", "4a90800",
                        "`measured_by_version`"):
            with self.subTest(gerekli=gerekli):
                self.assertIn(gerekli, bolum)
        ajan = (BURASI / "alca_pi_agent.py").read_text(encoding="utf-8")
        self.assertIn("counter.mode == 'pulse'", ajan)


class BounceNotuTests(unittest.TestCase):
    """ALCA_BOUNCE_SECONDS notu tarihsel olarak doğru: 391b844 öncesi ajan onu kullanıyordu."""

    def test_hicbir_zaman_kullanilmadi_denmez(self):
        yanlislar = ("hicbir zaman kullan", "hiçbir zaman kullan", "hic kullanmadi", "hic etkisi yoktu")
        for dosya in ("README.md", "alca-pi-agent.env.example", "install.sh", "alca_pi_agent.py"):
            metin = (BURASI / dosya).read_text(encoding="utf-8")
            for yanlis in yanlislar:
                with self.subTest(dosya=dosya, yanlis=yanlis):
                    self.assertNotIn(yanlis, metin)

    def test_not_tarihi_ve_eski_kullanimi_soyler(self):
        for dosya in ("README.md", "alca-pi-agent.env.example"):
            metin = (BURASI / dosya).read_text(encoding="utf-8")
            with self.subTest(dosya=dosya):
                self.assertIn("Temmuz 2026", metin)
                self.assertIn("391b844", metin)
                self.assertIn("bounce_time", metin)


class EskiOnekTests(unittest.TestCase):
    """Sahadaki eski env dosyası UDAR_ önekli (geriye dönük uyumluluk).

    install.sh tek seferde geçirir; ajan yine de eski ayarla tek başına çalışmalı.
    Önce ALCA_X, yoksa ya da boşsa UDAR_X. Geçişin kendisi: test_pi_gecis.py.
    """

    # load_config'in okuduğu HER anahtar, öndeğerinden farklı bir değerle.
    DEGERLER = {
        "CRM_URL": "https://ornek.test",
        "DEVICE_TOKEN": "cihaz-tokeni",
        "GPIO_BCM": "5",
        "PULL_UP": "true",
        "HTTP_TIMEOUT": "9",
        "QUEUE_DB": "/tmp/ornek/kuyruk.sqlite3",
        "MEASUREMENT_MODE": "duration",
        "PULSE_EDGE": "falling",
        "POLL_INTERVAL_SECONDS": "0.01",
        "PULSE_MIN_ACTIVE_SECONDS": "0.03",
        "PULSE_REARM_SECONDS": "0.3",
        "PULSE_MAX_ACTIVE_SECONDS": "11",
        "PULSE_MIN_INTERVAL_SECONDS": "0.4",
        "PULSE_CAPTURE_SECONDS": "0.07",
        "PULSE_MIN_CYCLE_SECONDS": "3.5",
        "DURATION_UNIT": "minutes",
        "MIN_DURATION_SECONDS": "1.1",
        "DURATION_START_STABLE_SECONDS": "0.5",
        "DURATION_STOP_STABLE_SECONDS": "0.6",
        "DURATION_DROPOUT_GRACE_SECONDS": "2.5",
        "DURATION_DROPOUT_LOG_INTERVAL_SECONDS": "31",
        "DURATION_ACTIVE_LEVEL": "low",
        "DAILY_RESET": "false",
        "LINE_ID": "12",
        "STATION_CODE": "M-01",
        "OPERATOR_ID": "7",
        "NOTE": "deneme notu",
        "SEND_RETRY_BASE_SECONDS": "6",
        "SEND_RETRY_VALIDATION_SECONDS": "61",
        "SEND_RETRY_MAX_SECONDS": "301",
        "CONFIG_REFRESH_SECONDS": "120",
    }

    @staticmethod
    def _yalniz(**degerler):
        return mock.patch.dict(os.environ, degerler, clear=True)

    def _onekli(self, onek, degerler=None):
        return {onek + k: v for k, v in (degerler or self.DEGERLER).items()}

    def test_liste_ajanin_okudugu_her_anahtari_kapsar(self):
        metin = (BURASI / "alca_pi_agent.py").read_text(encoding="utf-8")
        okunan = set(re.findall(r'env\(\s*"ALCA_([A-Z_]+)"', metin)) - {"BOUNCE_SECONDS"}
        self.assertEqual(okunan, set(self.DEGERLER))

    def test_her_anahtar_eski_onekle_de_okunur(self):
        with self._yalniz(**self._onekli("ALCA_")):
            yeni = load_config()
        with self._yalniz(**self._onekli("UDAR_")):
            eski = load_config()
        self.assertEqual(eski, yeni)
        # Eşitlik öndeğerlerden gelmesin: her alan öndeğerinden farklı okunmuş olmalı.
        ondeger = Config(crm_url="x", device_token="y")
        for alan in fields(Config):
            with self.subTest(alan=alan.name):
                self.assertNotEqual(getattr(eski, alan.name), getattr(ondeger, alan.name))

    def test_ikisi_de_varsa_yeni_onek_kazanir(self):
        # Eski tarafta hepsi öndeğerler: tek bir anahtar bile eskiden okunursa eşitlik bozulur.
        with self._yalniz(**self._onekli("ALCA_")):
            yalniz_yeni = load_config()
        eski = self._onekli("UDAR_", {k: "bozuk-eski-deger" for k in self.DEGERLER})
        with self._yalniz(**eski, **self._onekli("ALCA_")):
            self.assertEqual(load_config(), yalniz_yeni)

    def test_yanlis_degeri_yeni_onekte_de_kazanir_bool(self):
        with self._yalniz(ALCA_CRM_URL="u", ALCA_DEVICE_TOKEN="t",
                          ALCA_PULL_UP="false", UDAR_PULL_UP="true",
                          ALCA_DAILY_RESET="false", UDAR_DAILY_RESET="true"):
            config = load_config()
        self.assertFalse(config.pull_up)
        self.assertFalse(config.daily_reset)

    def test_bos_yeni_anahtar_yokmus_gibidir_eskiye_duser(self):
        with self._yalniz(ALCA_CRM_URL="", UDAR_CRM_URL="https://eski.test",
                          ALCA_DEVICE_TOKEN="  ", UDAR_DEVICE_TOKEN="eski-token",
                          ALCA_GPIO_BCM="", UDAR_GPIO_BCM="6",
                          ALCA_PULL_UP="", UDAR_PULL_UP="true",
                          ALCA_HTTP_TIMEOUT="", UDAR_HTTP_TIMEOUT="8"):
            config = load_config()
        self.assertEqual(config.crm_url, "https://eski.test")
        self.assertEqual(config.device_token, "eski-token")
        self.assertEqual(config.gpio_bcm, 6)
        self.assertTrue(config.pull_up)
        self.assertEqual(config.timeout, 8.0)

    def test_iki_onek_de_bossa_ondeger(self):
        with self._yalniz(UDAR_CRM_URL="https://eski.test", UDAR_DEVICE_TOKEN="t",
                          ALCA_GPIO_BCM="", UDAR_GPIO_BCM="",
                          ALCA_POLL_INTERVAL_SECONDS=" ", UDAR_POLL_INTERVAL_SECONDS=" ",
                          UDAR_SEND_RETRY_BASE_SECONDS="", UDAR_DAILY_RESET="",
                          UDAR_MEASUREMENT_MODE="", UDAR_NOTE=""):
            config = load_config()
        self.assertEqual(config.gpio_bcm, 17)
        self.assertEqual(config.poll_interval_seconds, 0.002)
        self.assertEqual(config.send_retry_base_seconds, 5.0)
        self.assertTrue(config.daily_reset)
        self.assertEqual(config.measurement_mode, "pulse")
        self.assertEqual(config.note, "GPIO event")

    def test_zorunlu_ayar_iki_onekte_de_yoksa_durur(self):
        with self._yalniz(ALCA_CRM_URL="", UDAR_CRM_URL=""):
            with self.assertRaises(SystemExit) as ctx:
                load_config()
        self.assertIn("ALCA_CRM_URL", str(ctx.exception.code))

    def test_bozuk_sayi_mesaji_dosyadaki_anahtari_soyler(self):
        for anahtar, cagri in (
            ("UDAR_GPIO_BCM", lambda: alca_pi_agent.int_env("ALCA_GPIO_BCM", "17")),
            ("UDAR_HTTP_TIMEOUT", lambda: alca_pi_agent.float_env("ALCA_HTTP_TIMEOUT", "5")),
        ):
            with self.subTest(anahtar=anahtar), self._yalniz(**{anahtar: "cop"}):
                with self.assertRaises(SystemExit) as ctx:
                    cagri()
                self.assertIn(anahtar, str(ctx.exception.code))
                self.assertIn("install.sh --configure", str(ctx.exception.code))

    def test_bozuk_eski_deger_yeni_anahtar_varken_okunmaz(self):
        with self._yalniz(ALCA_GPIO_BCM="4", UDAR_GPIO_BCM="cop"):
            self.assertEqual(alca_pi_agent.int_env("ALCA_GPIO_BCM", "17"), 4)

    def test_bounce_uyarisi_iki_adla_da(self):
        with self._yalniz():
            self.assertIsNone(alca_pi_agent.bounce_notu())
        with self._yalniz(ALCA_BOUNCE_SECONDS=""):
            self.assertIsNone(alca_pi_agent.bounce_notu())
        with self._yalniz(UDAR_BOUNCE_SECONDS="0.2"):
            self.assertIn("UDAR_BOUNCE_SECONDS", alca_pi_agent.bounce_notu())
        with self._yalniz(ALCA_BOUNCE_SECONDS="0.2"):
            self.assertIn("ALCA_BOUNCE_SECONDS", alca_pi_agent.bounce_notu())
        # Bozuk değer ajanı çökertmez (21 Eylül) ve config'e girmez.
        with self._yalniz(UDAR_CRM_URL="u", UDAR_DEVICE_TOKEN="t", UDAR_BOUNCE_SECONDS="cop"):
            self.assertFalse(hasattr(load_config(), "bounce_time"))

    def test_env_dosyasi_once_yeni_yoksa_eski(self):
        with tempfile.TemporaryDirectory() as klasor:
            yeni, eski = Path(klasor) / "yeni.env", Path(klasor) / "eski.env"
            self.assertEqual(alca_pi_agent.yeni_yoksa_eski(str(yeni), str(eski)), str(yeni))
            eski.write_text("")
            self.assertEqual(alca_pi_agent.yeni_yoksa_eski(str(yeni), str(eski)), str(eski))
            yeni.write_text("")
            self.assertEqual(alca_pi_agent.yeni_yoksa_eski(str(yeni), str(eski)), str(yeni))
        self.assertIn(alca_pi_agent.ENV_DOSYASI, {"/etc/alca-pi-agent.env", "/etc/udar-pi-agent.env"})

    def test_kuyruk_yolu_verilmemisse_eski_kuyruk_kaybolmaz(self):
        with tempfile.TemporaryDirectory() as klasor:
            yeni, eski = Path(klasor) / "yeni" / "q.db", Path(klasor) / "eski" / "q.db"
            eski.parent.mkdir()
            with self._yalniz(UDAR_CRM_URL="u", UDAR_DEVICE_TOKEN="t"), \
                    mock.patch.object(alca_pi_agent, "KUYRUK_DOSYASI", str(yeni)), \
                    mock.patch.object(alca_pi_agent, "ESKI_KUYRUK_DOSYASI", str(eski)):
                self.assertEqual(load_config().queue_db, yeni)   # ikisi de yok
                eski.write_text("")
                self.assertEqual(load_config().queue_db, eski)   # yalnız eski var
                yeni.parent.mkdir()
                yeni.write_text("")
                self.assertEqual(load_config().queue_db, yeni)   # ikisi de var

    def test_verilen_kuyruk_yoluna_saygi_duyulur(self):
        with self._yalniz(UDAR_CRM_URL="u", UDAR_DEVICE_TOKEN="t", UDAR_QUEUE_DB="/data/eski.db"):
            self.assertEqual(str(load_config().queue_db), "/data/eski.db")
        with self._yalniz(UDAR_CRM_URL="u", UDAR_DEVICE_TOKEN="t", UDAR_QUEUE_DB="/data/eski.db",
                          ALCA_QUEUE_DB="/data/yeni.db"):
            self.assertEqual(str(load_config().queue_db), "/data/yeni.db")

    def test_teshis_araci_eski_ayar_dosyasini_okur(self):
        args = argparse.Namespace(pin=None, pull_up=None, edge=None, min_active=None, rearm=None,
                                  max_active=None, min_interval=None)
        dosya = {"UDAR_GPIO_BCM": "17", "UDAR_PULL_UP": "true", "UDAR_PULSE_EDGE": "falling",
                 "UDAR_PULSE_MIN_ACTIVE_SECONDS": "0.05", "UDAR_PULSE_REARM_SECONDS": "0.5",
                 "UDAR_PULSE_MAX_ACTIVE_SECONDS": "12", "UDAR_PULSE_MIN_INTERVAL_SECONDS": "0.3"}
        beklenen = {"pin": 17, "pull_up": True, "edge": "falling", "min_active": 0.05, "rearm": 0.5,
                    "max_active": 12.0, "min_interval": 0.3, "capture": 0.0}
        self.assertEqual(diagnose_gpio.ayarlari_belirle(args, dosya), beklenen)
        # İkisi de varsa yeni önek kazanır; yeni anahtar boşsa eskisi okunur.
        dosya.update(ALCA_GPIO_BCM="22", ALCA_PULL_UP="false", ALCA_PULSE_EDGE="", ALCA_PULSE_REARM_SECONDS="")
        self.assertEqual(
            diagnose_gpio.ayarlari_belirle(args, dosya),
            {**beklenen, "pin": 22, "pull_up": False},
        )

    def test_teshis_araci_bozuk_eski_degerde_anahtari_soyler(self):
        cikti = io.StringIO()
        with contextlib.redirect_stdout(cikti):
            self.assertEqual(diagnose_gpio._dosyadan_sayi({"UDAR_GPIO_BCM": "cop"}, "ALCA_GPIO_BCM", 27), 27)
        self.assertIn("UDAR_GPIO_BCM", cikti.getvalue())

    def test_taze_kurulum_dosyalarinda_eski_ad_yok(self):
        for dosya in ("alca-pi-agent.env.example", "alca-pi-agent.service"):
            with self.subTest(dosya=dosya):
                self.assertNotIn("udar", (BURASI / dosya).read_text(encoding="utf-8").lower())

    def test_surum_artti_sunucu_alani_ayni(self):
        self.assertGreater(AGENT_VERSION, "2026.09.30")
        config = Config(crm_url="https://x.test", device_token="t")
        govde = alca_pi_agent.build_payload(config, sequence=1, delta=1.0, total=1.0, measured_at="2026-10-31T00:00:00+00:00")
        self.assertEqual(govde["measured_by_version"], AGENT_VERSION)
        self.assertEqual(
            set(govde),
            {"token", "event_type", "quantity_delta", "counter_value", "counter", "gpio", "timestamp",
             "measured_by_version", "host", "note", "idempotency_key"},
        )
        self.assertEqual(config.endpoint, "https://x.test/api/production/pi/events/")


# ---------------------------------------------------------------------------
# 2026-11: çok girişli (çok portlu) cihaz
#
# Bir Pi bir makinede 2+ portu okur; girişler (pin, mod, agent_params) CRM'den
# gelir (/api/production/pi/config/), sunucu onları formülle birleştirir. CRM'de
# giriş yoksa, sunucu bu adresi bilmiyorsa (404/405) ya da açılışta sunucuya
# ulaşılamıyor ve önbellek yoksa ajan ESKİSİ GİBİ tek pinle sayar.
# ---------------------------------------------------------------------------

import queue as kuyruk_modulu
import time
from dataclasses import replace

from alca_pi_agent import (
    AGENT_PARAMS,
    ESKI_SUNUCU_SURUMU,
    ConfigError,
    DeviceConfigSource,
    FetchResult,
    ReaderSupervisor,
    config_cache_path,
    fetch_device_config,
    istasyon_kodu_uyarisi,
    legacy_spec,
    parse_agent_params,
    read_config_cache,
    reader_specs,
    run_supervisor,
    token_fingerprint,
    write_config_cache,
)

GIZLI_TOKEN = "gizli-cihaz-tokeni-7f3a9c"


def _taban(**degerler):
    return Config(crm_url="https://ornek.test", device_token=GIZLI_TOKEN, **degerler)


def _giris(kod, pin, mod="pulse", **params):
    return {"code": kod, "name": f"Giris {kod}", "gpio_bcm": pin, "mode": mod, "agent_params": params}


def _govde(*girisler, surum="a1b2c3"):
    return {"device": {"name": "Pres 1", "measurement_mode": "pulse"}, "inputs": list(girisler), "config_version": surum}


def _cevap(status_code, govde=None, text=None):
    if text is None:
        text = json.dumps(govde) if govde is not None else ""
    return types.SimpleNamespace(status_code=status_code, text=text, headers={})


class _Oturum:
    """requests.Session yerine: sıradaki cevabı (ya da hatayı) verir, istekleri kaydeder."""

    def __init__(self, *cevaplar):
        self.cevaplar = list(cevaplar)
        self.istekler = []

    def post(self, url, json, timeout):  # noqa: A002 (requests imzası)
        self.istekler.append((url, json, timeout))
        cevap = self.cevaplar.pop(0) if len(self.cevaplar) > 1 else self.cevaplar[0]
        if isinstance(cevap, BaseException):
            raise cevap
        return cevap


class CihazAyariIstegiTests(unittest.TestCase):
    def test_istek_adresi_ve_govdesi(self):
        oturum = _Oturum(_cevap(200, _govde(_giris("a", 17))))
        sonuc = fetch_device_config(_taban(), oturum)
        self.assertEqual(sonuc.kind, "config")
        self.assertEqual(sonuc.body["config_version"], "a1b2c3")
        url, govde, sure = oturum.istekler[0]
        self.assertEqual(url, "https://ornek.test/api/production/pi/config/")
        self.assertEqual(govde, {"token": GIZLI_TOKEN})
        self.assertEqual(sure, 5.0)

    def test_eski_sunucu_404_405(self):
        for kod in (404, 405):
            with self.subTest(kod=kod):
                self.assertEqual(fetch_device_config(_taban(), _Oturum(_cevap(kod, text="Not Found"))).kind, "legacy_server")

    def test_hatalar_tokeni_yazmaz(self):
        for cevap in (
            _cevap(403, {"detail": "Geçersiz cihaz erişim anahtarı."}),
            _cevap(500, text=f"hata: token={GIZLI_TOKEN}"),
            _cevap(200, text="<html>"),
            _cevap(200, text="[1, 2]"),
            alca_pi_agent.requests.RequestException(f"https://ornek.test baglanamadi {GIZLI_TOKEN}"),
        ):
            with self.subTest(cevap=cevap):
                sonuc = fetch_device_config(_taban(), _Oturum(cevap))
                self.assertEqual(sonuc.kind, "error")
                self.assertTrue(sonuc.detail)
                self.assertNotIn(GIZLI_TOKEN, sonuc.detail)
        self.assertIn("403", fetch_device_config(_taban(), _Oturum(_cevap(403, {}))).detail)


class AgentParamsTests(unittest.TestCase):
    def test_her_anahtar_bir_ortam_ayarina_ve_config_alanina_karsilik_gelir(self):
        # 1:1 eşleme: agent_params anahtarı = ortam adı (ALCA_ öneksiz, küçük harf) = Config alanı.
        alanlar = {alan.name for alan in fields(Config)}
        okunan = set(re.findall(r'env\(\s*"ALCA_([A-Z_]+)"', (BURASI / "alca_pi_agent.py").read_text(encoding="utf-8")))
        for anahtar in AGENT_PARAMS:
            with self.subTest(anahtar=anahtar):
                self.assertIn(anahtar, alanlar)
                self.assertIn(anahtar.upper(), okunan)

    def test_degerler_okunur_ortam_adi_da_kabul_edilir(self):
        degerler, uyarilar = parse_agent_params({
            "pulse_edge": "FALLING", "ALCA_PULSE_REARM_SECONDS": "0.35", "pull_up": "true",
            "pulse_min_active_seconds": 0.05, "daily_reset": False, "duration_active_level": "low",
            "duration_dropout_grace_seconds": 2,
        })
        self.assertEqual(degerler, {
            "pulse_edge": "falling", "pulse_rearm_seconds": 0.35, "pull_up": True, "pulse_min_active_seconds": 0.05,
            "daily_reset": False, "duration_active_level": "low", "duration_dropout_grace_seconds": 2.0,
        })
        self.assertEqual(uyarilar, [])

    def test_bilinmeyen_anahtar_yok_sayilir_ve_yazilir(self):
        degerler, uyarilar = parse_agent_params(
            {"carpan": 4, "bounce_seconds": 0.2, "gpio_bcm": 5, "pulse_edge": "rising"}, etiket="giris a: ",
        )
        self.assertEqual(degerler, {"pulse_edge": "rising"})
        self.assertEqual(len(uyarilar), 3)
        self.assertTrue(all(u.startswith("giris a: agent_params.") for u in uyarilar))
        self.assertIn("carpan", " ".join(uyarilar))

    def test_bozuk_deger_reddedilir(self):
        for params in ({"pulse_edge": "yukari"}, {"pulse_rearm_seconds": "cok"}, {"pulse_rearm_seconds": -1},
                       {"pull_up": "belki"}, {"pulse_min_active_seconds": True}, {"poll_interval_seconds": 0},
                       {"pulse_max_active_seconds": float("nan")}, {"pulse_edge": "rising", "ALCA_PULSE_EDGE": "falling"},
                       ["pulse_edge"]):
            with self.subTest(params=params), self.assertRaises(ConfigError):
                parse_agent_params(params)


class GirisDuzeniTests(unittest.TestCase):
    """reader_specs: sunucu cevabından okuyucular."""

    def test_giris_yoksa_tek_pin_eski_ayarla(self):
        taban = _taban(gpio_bcm=27, measurement_mode="duration")
        for govde in ({"inputs": []}, {"inputs": None}, {}, _govde()):
            with self.subTest(govde=govde):
                specs, uyarilar = reader_specs(taban, govde)
                self.assertEqual(specs, [legacy_spec(taban)])
                self.assertIs(specs[0].config, taban)
                self.assertEqual(uyarilar, [])

    def test_iki_vurus_bir_sure_girisi(self):
        taban = _taban(gpio_bcm=27, pulse_rearm_seconds=0.3, duration_dropout_grace_seconds=2.0)
        specs, _ = reader_specs(taban, _govde(
            _giris("a", 17), _giris("b", 22, pulse_edge="falling", pull_up=True), _giris("c", 23, "duration"),
        ))
        self.assertEqual([(s.code, s.config.gpio_bcm, s.config.measurement_mode) for s in specs],
                         [("a", 17, "pulse"), ("b", 22, "pulse"), ("c", 23, "duration")])
        a, b, c = (s.config for s in specs)
        # Verilmeyen ayar ortamdan (env dosyası), verilen agent_params'tan.
        self.assertEqual((a.pulse_edge, a.pull_up, a.pulse_rearm_seconds), ("rising", False, 0.3))
        self.assertEqual((b.pulse_edge, b.pull_up, b.pulse_rearm_seconds), ("falling", True, 0.3))
        self.assertEqual(c.duration_dropout_grace_seconds, 2.0)
        # Cihaz düzeyindeki ayarlar her girişte aynı.
        self.assertTrue(all(s.config.device_token == GIZLI_TOKEN and s.config.queue_db == taban.queue_db for s in specs))

    def test_kullanilamaz_duzen_butunuyle_reddedilir(self):
        for girisler in (
            [_giris("a", 17), _giris("b", 17)],          # aynı pin iki kez sayılırdı
            [_giris("a", 17), _giris("a", 22)],          # aynı kod
            [_giris("a", 40)],                           # BCM pini değil
            [_giris("a", True)],
            [_giris("a", 17, "sayac")],
            [_giris("", 17)],
            [_giris("a b", 17)],
            [_giris("a", 17, pulse_edge="yukari")],
            ["a"],
        ):
            with self.subTest(girisler=girisler), self.assertRaises(ConfigError):
                reader_specs(_taban(), {"inputs": girisler})
        with self.assertRaises(ConfigError):
            reader_specs(_taban(), {"inputs": {"a": 17}})

    def test_riskli_pin_uyarilir_ama_kullanilir(self):
        specs, uyarilar = reader_specs(_taban(), _govde(_giris("a", 2)))
        self.assertEqual(specs[0].config.gpio_bcm, 2)
        self.assertIn("I2C", " ".join(uyarilar))

    def test_ad_degisimi_okuyucuyu_yeniden_baslatmaz(self):
        bir = reader_specs(_taban(), _govde(_giris("a", 17)))[0][0]
        iki = reader_specs(_taban(), _govde({**_giris("a", 17), "name": "Yeni ad"}))[0][0]
        self.assertEqual(bir, iki)


class CihazAyariKaynagiTests(unittest.TestCase):
    """DeviceConfigSource: açılış, sürüm değişimi, önbellek."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.queue_db = Path(self._tmp.name) / "machine_events.sqlite3"
        self.cache = config_cache_path(self.queue_db)
        self.cikti = io.StringIO()
        sessiz = contextlib.ExitStack()
        sessiz.enter_context(contextlib.redirect_stdout(self.cikti))
        sessiz.enter_context(contextlib.redirect_stderr(self.cikti))
        self.addCleanup(sessiz.close)

    def _kaynak(self, token=GIZLI_TOKEN):
        return DeviceConfigSource(Config(crm_url="https://ornek.test", device_token=token, gpio_bcm=27,
                                         queue_db=self.queue_db), cache_path=self.cache)

    @staticmethod
    def _sonuclar(*sonuclar):
        q = kuyruk_modulu.Queue()
        for sonuc in sonuclar:
            q.put(sonuc)
        return q

    def test_istasyon_kodu_cihazinkinden_farkliysa_bir_kez_uyarir(self):
        kaynak = DeviceConfigSource(Config(crm_url="https://ornek.test", device_token=GIZLI_TOKEN, gpio_bcm=27,
                                           queue_db=self.queue_db, station_code="GIBEN"), cache_path=self.cache)
        govde = _govde()
        govde["device"]["station_code"] = "GIBEN-1"
        kaynak.plan_from(govde, version="v1", source="CRM")
        kaynak.plan_from(govde, version="v1", source="CRM")
        self.assertEqual(self.cikti.getvalue().count("ALCA_STATION_CODE=GIBEN ama"), 1)
        self.assertIn("GIBEN-1", self.cikti.getvalue())
        # Boş ayar, aynı kod ya da alanı bilmeyen eski sunucu uyarı vermez.
        self.assertIsNone(istasyon_kodu_uyarisi("", "GIBEN-1"))
        self.assertIsNone(istasyon_kodu_uyarisi("GIBEN-1", "GIBEN-1"))
        self.assertIsNone(istasyon_kodu_uyarisi("GIBEN", None))

    def test_onbellek_kuyruk_dosyasinin_yaninda(self):
        self.assertEqual(self.cache, self.queue_db.with_name("machine_events.sqlite3.config.json"))

    def test_eski_sunucu_tek_pin(self):
        plan = self._kaynak().boot_plan(self._sonuclar(FetchResult("legacy_server", None, "HTTP 404")), wait_seconds=0)
        self.assertTrue(plan.legacy)
        self.assertEqual(plan.version, ESKI_SUNUCU_SURUMU)
        self.assertEqual(plan.specs[0].config.gpio_bcm, 27)

    def test_girissiz_cevap_tek_pin(self):
        plan = self._kaynak().boot_plan(self._sonuclar(FetchResult("config", _govde(), "")), wait_seconds=0)
        self.assertTrue(plan.legacy)

    def test_ulasilamiyorsa_ve_onbellek_yoksa_tek_pin(self):
        plan = self._kaynak().boot_plan(self._sonuclar(FetchResult("error", None, "baglanti hatasi")), wait_seconds=0)
        self.assertTrue(plan.legacy)
        self.assertIsNone(plan.version)
        # Cevap hiç gelmezse de (DNS takıldı) sayım beklemeden tek pinle başlar.
        plan = self._kaynak().boot_plan(self._sonuclar(), wait_seconds=0)
        self.assertTrue(plan.legacy)
        self.assertFalse(self.cache.exists())

    def test_cok_girisli_duzen_ve_onbellek(self):
        kaynak = self._kaynak()
        plan = kaynak.boot_plan(self._sonuclar(FetchResult("config", _govde(_giris("a", 17), _giris("b", 22)), "")),
                                wait_seconds=0)
        self.assertFalse(plan.legacy)
        self.assertEqual([s.code for s in plan.specs], ["a", "b"])
        self.assertEqual(plan.source, "sunucu")
        # Önbellek token taşımaz, yalnız özetini.
        metin = self.cache.read_text(encoding="utf-8")
        self.assertNotIn(GIZLI_TOKEN, metin)
        self.assertEqual(json.loads(metin)["token_fingerprint"], token_fingerprint(GIZLI_TOKEN))

        # Yeniden açılış, sunucu yok: önbellekteki düzen HEMEN (sunucu beklenmez).
        yeniden = self._kaynak()
        plan2 = yeniden.boot_plan(self._sonuclar(), wait_seconds=30)
        self.assertEqual(plan2.source, "onbellek")
        self.assertEqual(plan2.specs, plan.specs)
        # Sunucunun aynı sürümlü cevabı düzeni değiştirmez.
        self.assertIsNone(yeniden.handle(FetchResult("config", _govde(_giris("a", 17), _giris("b", 22)), "")))

    def test_baska_cihazin_onbellegi_kullanilmaz(self):
        write_config_cache(self.cache, "baska-token", _govde(_giris("a", 17)))
        self.assertIsNone(read_config_cache(self.cache, GIZLI_TOKEN))
        self.assertTrue(self._kaynak().boot_plan(self._sonuclar(), wait_seconds=0).legacy)

    def test_bozuk_onbellek_tek_pine_duser(self):
        self.cache.write_text("{bozuk", encoding="utf-8")
        self.assertTrue(self._kaynak().boot_plan(self._sonuclar(), wait_seconds=0).legacy)

    def test_surum_degisince_yeni_duzen_degismezse_yok(self):
        kaynak = self._kaynak()
        kaynak.boot_plan(self._sonuclar(FetchResult("legacy_server", None, "HTTP 404")), wait_seconds=0)
        v1 = FetchResult("config", _govde(_giris("a", 17), surum="v1"), "")
        plan = kaynak.handle(v1)
        self.assertEqual([s.code for s in plan.specs], ["a"])
        self.assertIsNone(kaynak.handle(v1))
        self.assertIsNone(kaynak.handle(FetchResult("error", None, "HTTP 502: Bad Gateway")))
        plan = kaynak.handle(FetchResult("config", _govde(_giris("a", 17), _giris("b", 22), surum="v2"), ""))
        self.assertEqual([s.code for s in plan.specs], ["a", "b"])
        # CRM'de girişler silinince tek pinli düzene dönülür.
        self.assertTrue(kaynak.handle(FetchResult("config", _govde(surum="v3"), "")).legacy)
        # Sunucu eski sürüme dönerse (404) de.
        kaynak.handle(FetchResult("config", _govde(_giris("a", 17), surum="v4"), ""))
        self.assertTrue(kaynak.handle(FetchResult("legacy_server", None, "HTTP 404")).legacy)

    def test_kullanilamaz_surum_mevcut_duzeni_korur_ve_bir_kez_yazilir(self):
        kaynak = self._kaynak()
        kaynak.handle(FetchResult("config", _govde(_giris("a", 17), surum="v1"), ""))
        bozuk = FetchResult("config", _govde(_giris("a", 17), _giris("b", 17), surum="v2"), "")
        self.assertIsNone(kaynak.handle(bozuk))
        self.assertIsNone(kaynak.handle(bozuk))
        self.assertEqual(kaynak.version, "v1")
        self.assertEqual(self.cikti.getvalue().count("GPIO17 iki giriste"), 1)
        self.assertEqual(read_config_cache(self.cache, GIZLI_TOKEN)["config_version"], "v1")

    def test_surumsuz_cevapta_icerikten_surum(self):
        kaynak = self._kaynak()
        govde = {"inputs": [_giris("a", 17)]}
        self.assertIsNotNone(kaynak.handle(FetchResult("config", govde, "")))
        self.assertIsNone(kaynak.handle(FetchResult("config", dict(govde), "")))
        self.assertIsNotNone(kaynak.handle(FetchResult("config", {"inputs": [_giris("a", 22)]}, "")))

    def test_token_hicbir_satira_yazilmaz(self):
        kaynak = self._kaynak()
        kaynak.boot_plan(self._sonuclar(FetchResult("error", None, "x")), wait_seconds=0)
        for sonuc in (FetchResult("config", _govde(_giris("a", 17, bilinmeyen=GIZLI_TOKEN)), ""),
                      FetchResult("config", _govde(_giris("a", 17), _giris("b", 17), surum="v9"), ""),
                      FetchResult("config", _govde(_giris("a", 17, pulse_edge=GIZLI_TOKEN), surum="v10"), "")):
            kaynak.handle(sonuc)
        self.assertNotIn(GIZLI_TOKEN, self.cikti.getvalue())
        self.assertIn("bilinmeyen", self.cikti.getvalue())


class _SahtePinler:
    """gpiozero.DigitalInputDevice yerine: pin numarasına göre sinyal, sanal saat."""

    def __init__(self, sinyaller, saat):
        self.sinyaller = sinyaller
        self.saat = saat
        self.acik = []
        self.kapanan = []
        dis = self

        class Pin:
            def __init__(self, pin, pull_up=False):
                self.pin = pin
                dis.acik.append(pin)

            @property
            def value(self):
                return int(dis.sinyaller[self.pin](dis.saat[0]))

            def close(self):
                dis.kapanan.append(self.pin)

        self.Pin = Pin


class _SanalDurdurma:
    def __init__(self, saat, bitis, *, cut=False):
        self.saat = saat
        self.bitis = bitis
        self.cut_active_duration = cut

    def is_set(self):
        return self.saat[0] >= self.bitis

    def wait(self, sure):
        self.saat[0] = round(self.saat[0] + sure, 6)
        return self.is_set()


class _SahteZaman:
    def __init__(self, saat):
        self.saat = saat

    def monotonic(self):
        return self.saat[0]


def _vurus(*baslar, aktif=0.3):
    return lambda an: any(bas <= an < bas + aktif for bas in baslar)


class CokGirisliOlcumTests(unittest.TestCase):
    """Okuyucular gerçek ölçüm koduyla (run_pulse_mode / run_duration_mode)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.saat = [0.0]
        self.kuyruk = PersistentQueue(Path(self._tmp.name) / "q.sqlite3", boot_id="t", monotonic=lambda: self.saat[0])

    def _calistir(self, specs, sinyaller, bitis, *, cut=False):
        pinler = _SahtePinler(sinyaller, self.saat)
        with mock.patch.object(alca_pi_agent, "DigitalInputDevice", pinler.Pin), \
                mock.patch.object(alca_pi_agent, "time", _SahteZaman(self.saat)), \
                contextlib.redirect_stdout(io.StringIO()):
            for spec in specs:
                self.saat[0] = 0.0
                alca_pi_agent.run_reader(spec, self.kuyruk, _SanalDurdurma(self.saat, bitis, cut=cut), None)
        return pinler

    def _kayitlar(self):
        with sqlite3.connect(self.kuyruk.db_path) as conn:
            return [json.loads(s[0]) for s in conn.execute("SELECT payload FROM events ORDER BY id")]

    def test_uc_giris_etiketli_kendi_sayaciyla(self):
        taban = _taban(gpio_bcm=27, poll_interval_seconds=0.01)
        specs, _ = reader_specs(taban, _govde(
            _giris("a", 17), _giris("b", 22, pulse_edge="falling"), _giris("c", 23, "duration"),
        ))
        sinyaller = {
            17: _vurus(1.0, 2.0, 3.0),
            22: lambda an: not _vurus(1.5, 3.5)(an),   # falling: boşta 1
            23: lambda an: 2.0 <= an < 6.0,           # 4 sn çalışma
        }
        pinler = self._calistir(specs, sinyaller, 9.0)
        kayitlar = self._kayitlar()
        gruplar = {kod: [k for k in kayitlar if k["input"] == kod] for kod in ("a", "b", "c")}
        self.assertEqual({kod: len(g) for kod, g in gruplar.items()}, {"a": 3, "b": 2, "c": 1})
        self.assertEqual(len(kayitlar), 6)
        # Günlük sayaç ve sıra numarası girişe ait.
        self.assertEqual([k["counter"]["total"] for k in gruplar["a"]], [1, 2, 3])
        self.assertEqual([k["counter"]["daily_sequence"] for k in gruplar["b"]], [1, 2])
        self.assertAlmostEqual(gruplar["c"][0]["counter"]["total"], 4.0, delta=0.05)
        # gpio o girişin pini; yapı bugünkü kayıtla aynı.
        for kod, pin in (("a", 17), ("b", 22), ("c", 23)):
            for kayit in gruplar[kod]:
                self.assertEqual(kayit["gpio"], {"bcm": pin, "physical_pin": alca_pi_agent.GPIO_TO_PHYSICAL_PIN[pin],
                                                 "gnd_physical_pin": 9})
        self.assertEqual(set(gruplar["a"][0]["pulse"]), {"edge", "active_seconds", "validated_cycle"})
        self.assertEqual(gruplar["b"][0]["pulse"]["edge"], "falling")
        self.assertNotIn("pulse", gruplar["c"][0])
        self.assertEqual(gruplar["c"][0]["counter"]["mode"], "duration")
        self.assertEqual(
            set(gruplar["c"][0]["duration"]),
            {"started_at", "ended_at", "seconds", "is_final_chunk", "validated_cycle", "ignored_dropout_count",
             "ignored_dropout_seconds", "dropout_grace_seconds"},
        )
        # Kayıt anahtarı benzersiz ve giriş kodunu taşır.
        anahtarlar = [k["idempotency_key"] for k in kayitlar]
        self.assertEqual(len(set(anahtarlar)), len(anahtarlar))
        host = socket_gethostname()
        for kayit in kayitlar:
            self.assertTrue(kayit["idempotency_key"].startswith(f"{GIZLI_TOKEN[:8]}-{host}-{kayit['input']}-"))
            self.assertLessEqual(len(kayit["idempotency_key"]), 160)
        # Her okuyucu pinini bıraktı; eski düzenin sayaç anahtarlarına dokunulmadı.
        self.assertEqual(sorted(pinler.kapanan), [17, 22, 23])
        self.assertEqual(self.kuyruk.get_state("daily_total", "yok"), "yok")
        self.assertEqual(float(self.kuyruk.get_state("input:a:daily_total")), 3.0)

    def test_tek_pinli_duzen_kaydi_eskisiyle_ayni(self):
        taban = _taban(gpio_bcm=27, poll_interval_seconds=0.01)
        self._calistir(reader_specs(taban, {"inputs": []})[0], {27: _vurus(1.0, 2.0)}, 4.0)
        kayitlar = self._kayitlar()
        self.assertEqual(len(kayitlar), 2)
        for kayit in kayitlar:
            self.assertNotIn("input", kayit)
            self.assertEqual(kayit["gpio"]["bcm"], 27)
            self.assertRegex(
                kayit["idempotency_key"],
                rf"^{re.escape(GIZLI_TOKEN[:8])}-{re.escape(socket_gethostname())}-\d{{4}}-\d\d-\d\d-\d+-[0-9a-f]{{12}}$",
            )
        self.assertEqual([k["counter"]["total"] for k in kayitlar], [1, 2])
        self.assertEqual(float(self.kuyruk.get_state("daily_total")), 2.0)

    def test_duzen_degisince_suren_calisma_kaydedilir(self):
        spec = reader_specs(_taban(poll_interval_seconds=0.01), _govde(_giris("c", 23, "duration")))[0][0]
        self._calistir([spec], {23: lambda an: an >= 2.0}, 10.0, cut=True)
        (kayit,) = self._kayitlar()
        self.assertEqual(kayit["input"], "c")
        self.assertIs(kayit["duration"]["cut_by_reconfigure"], True)
        self.assertAlmostEqual(kayit["duration"]["seconds"], 8.0, delta=0.05)

    def test_servis_durunca_suren_calisma_eskisi_gibi(self):
        spec = reader_specs(_taban(poll_interval_seconds=0.01), _govde(_giris("c", 23, "duration")))[0][0]
        self._calistir([spec], {23: lambda an: an >= 2.0}, 10.0, cut=False)
        self.assertEqual(self._kayitlar(), [])

    def test_es_zamanli_girisler_sayaci_karistirmaz(self):
        def yaz(kod):
            for _ in range(40):
                enqueue_measurement(_taban(), self.kuyruk, delta=1.0, input_code=kod)

        with contextlib.redirect_stdout(io.StringIO()):
            isler = [threading.Thread(target=yaz, args=(kod,)) for kod in ("a", "b", "c")]
            for is_ in isler:
                is_.start()
            for is_ in isler:
                is_.join()
        kayitlar = self._kayitlar()
        for kod in ("a", "b", "c"):
            with self.subTest(kod=kod):
                self.assertEqual(sorted(k["counter"]["daily_sequence"] for k in kayitlar if k["input"] == kod),
                                 list(range(1, 41)))
        self.assertEqual(len({k["idempotency_key"] for k in kayitlar}), 120)


def socket_gethostname():
    import socket
    return socket.gethostname()


class _SahteOkuyucular:
    """Okuyucu yerine: pini 'açar', durdurulana kadar bekler, çakışmayı kaydeder."""

    def __init__(self, patlayan=()):
        self.kilit = threading.Lock()
        self.acik = {}
        self.cakisma = []
        self.gecmis = []
        self.patlayan = set(patlayan)

    def __call__(self, spec, events, stop, clock):
        pin = spec.config.gpio_bcm
        with self.kilit:
            if pin in self.acik:
                self.cakisma.append(pin)
            self.acik[pin] = spec.key
            self.gecmis.append(("ac", spec.key, pin))
        try:
            if spec.key in self.patlayan:
                raise RuntimeError(f"GPIO{pin} mesgul")
            stop.wait()
        finally:
            with self.kilit:
                self.acik.pop(pin, None)
                self.gecmis.append(("kapa", spec.key, pin, stop.cut_active_duration))


class OkuyucuYoneticisiTests(unittest.TestCase):
    def setUp(self):
        self.okuyucular = _SahteOkuyucular()
        self.saat = [0.0]
        self.yonetici = ReaderSupervisor(None, runner=self.okuyucular, monotonic=lambda: self.saat[0])
        self.addCleanup(self.yonetici.stop_all)
        sessiz = contextlib.ExitStack()
        sessiz.enter_context(contextlib.redirect_stdout(io.StringIO()))
        sessiz.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.addCleanup(sessiz.close)

    def _bekle(self, kosul):
        son = time.monotonic() + 5
        while not kosul():
            self.assertLess(time.monotonic(), son, "okuyucu durumu beklenen hâle gelmedi")
            time.sleep(0.005)

    def _specs(self, *girisler):
        return reader_specs(_taban(gpio_bcm=27), _govde(*girisler))[0]

    def test_degismeyen_giris_kesintisiz_degisen_yeniden_acilir(self):
        self.yonetici.apply(self._specs())  # tek pin: GPIO27
        self._bekle(lambda: 27 in self.okuyucular.acik)
        # Tek pinden çok girişe: GPIO27 yeni düzende b girişi. Eski okuyucu pini
        # bırakmadan yenisi açılmaz.
        self.yonetici.apply(self._specs(_giris("a", 17), _giris("b", 27)))
        self._bekle(lambda: set(self.okuyucular.acik) == {17, 27})
        self.assertEqual(self.okuyucular.cakisma, [])
        self.assertIn(("kapa", "", 27, True), self.okuyucular.gecmis)
        a_is_parcacigi = self.yonetici.readers["a"].thread

        # Aynı düzen: hiçbir okuyucu yeniden başlamaz.
        self.yonetici.apply(self._specs(_giris("a", 17), _giris("b", 27)))
        self.assertIs(self.yonetici.readers["a"].thread, a_is_parcacigi)
        # Yalnız b'nin ayarı değişti: a kesintisiz.
        self.yonetici.apply(self._specs(_giris("a", 17), _giris("b", 27, pulse_edge="falling")))
        self.assertIs(self.yonetici.readers["a"].thread, a_is_parcacigi)
        self.assertEqual(self.yonetici.readers["b"].spec.config.pulse_edge, "falling")
        self._bekle(lambda: self.okuyucular.gecmis.count(("ac", "b", 27)) == 2)
        # b kalktı.
        self.yonetici.apply(self._specs(_giris("a", 17)))
        self._bekle(lambda: set(self.okuyucular.acik) == {17})
        self.yonetici.stop_all()
        self.assertEqual(self.okuyucular.acik, {})
        self.assertEqual(self.okuyucular.gecmis[-1], ("kapa", "a", 17, False))
        self.assertEqual(self.okuyucular.cakisma, [])

    def test_dusen_okuyucu_otekiler_sayarken_yeniden_baslar(self):
        self.okuyucular.patlayan = {"b"}
        self.yonetici.apply(self._specs(_giris("a", 17), _giris("b", 22)))
        self._bekle(lambda: not self.yonetici.readers["b"].thread.is_alive())
        self.yonetici.check()
        self.assertIsNotNone(self.yonetici.readers["b"].restart_at)
        self.yonetici.check()  # süre dolmadı
        self.assertEqual(self.okuyucular.gecmis.count(("ac", "b", 22)), 1)
        self.saat[0] += 5.0
        self.okuyucular.patlayan = set()
        self.yonetici.check()
        self._bekle(lambda: 22 in self.okuyucular.acik)
        self.assertEqual(self.yonetici.readers["b"].failures, 1)
        self.assertTrue(self.yonetici.readers["a"].thread.is_alive())


class YenidenYapilandirmaTests(unittest.TestCase):
    """run_supervisor: açılış, sürüm değişimi, kuyruk korunur (gerçek iş parçacıkları, sahte okuyucu)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.queue_db = Path(self._tmp.name) / "machine_events.sqlite3"
        self.config = Config(crm_url="https://ornek.test", device_token=GIZLI_TOKEN, gpio_bcm=27,
                             queue_db=self.queue_db, timeout=0.2)
        self.kuyruk = PersistentQueue(self.queue_db)
        self.okuyucular = _SahteOkuyucular()
        self.sonuclar = kuyruk_modulu.Queue()
        self.dur = threading.Event()
        self.cikti = io.StringIO()

    def _baslat(self):
        self.yonetici = ReaderSupervisor(self.kuyruk, runner=self.okuyucular)
        kaynak = DeviceConfigSource(self.config, cache_path=config_cache_path(self.queue_db))

        def calis():
            with contextlib.redirect_stdout(self.cikti), contextlib.redirect_stderr(self.cikti):
                run_supervisor(self.config, kaynak, self.yonetici, self.sonuclar, self.dur, tick=0.01)

        self.is_parcacigi = threading.Thread(target=calis, daemon=True)
        self.is_parcacigi.start()
        self.addCleanup(self._durdur)

    def _durdur(self):
        self.dur.set()
        self.is_parcacigi.join(timeout=5)

    def _bekle(self, kosul):
        son = time.monotonic() + 5
        while not kosul():
            self.assertLess(time.monotonic(), son, "beklenen duruma gelinmedi")
            time.sleep(0.005)

    def _acik(self):
        with self.okuyucular.kilit:
            return dict(self.okuyucular.acik)

    def test_eski_sunucu_tek_pinle_eskisi_gibi(self):
        self.sonuclar.put(FetchResult("legacy_server", None, "HTTP 404"))
        self._baslat()
        self._bekle(lambda: self._acik() == {27: ""})
        self._durdur()
        self.assertEqual(self._acik(), {})
        self.assertIn("TEK PIN", self.cikti.getvalue())

    def test_surum_degisince_yeniden_yapilandirir_kuyruk_kalir(self):
        self.kuyruk.put({"idempotency_key": "BEKLEYEN-1"})
        self._baslat()  # cevap yok: kısa beklemeden sonra tek pin
        self._bekle(lambda: self._acik() == {27: ""})
        self.sonuclar.put(FetchResult("config", _govde(_giris("a", 17), _giris("b", 22), surum="v1"), ""))
        self._bekle(lambda: self._acik() == {17: "a", 22: "b"})
        self.sonuclar.put(FetchResult("config", _govde(_giris("a", 17), _giris("b", 22), surum="v1"), ""))
        self.sonuclar.put(FetchResult("config", _govde(_giris("a", 17), _giris("b", 23, "duration"), surum="v2"), ""))
        self._bekle(lambda: self._acik() == {17: "a", 23: "b"})
        self.assertEqual(self.okuyucular.gecmis.count(("ac", "a", 17)), 1, "değişmeyen giriş yeniden açıldı")
        self.sonuclar.put(FetchResult("error", None, "HTTP 503"))
        self.sonuclar.put(FetchResult("config", _govde(surum="v3"), ""))
        self._bekle(lambda: self._acik() == {27: ""})
        self._durdur()
        self.assertEqual(self.okuyucular.cakisma, [])
        self.assertEqual(self.kuyruk.peek().payload["idempotency_key"], "BEKLEYEN-1")
        metin = self.cikti.getvalue()
        self.assertIn("COK GIRISLI, 2 giris (surum v1", metin)
        self.assertNotIn(GIZLI_TOKEN, metin)

    def test_acilista_onbellek_ag_beklemeden(self):
        write_config_cache(config_cache_path(self.queue_db), GIZLI_TOKEN, _govde(_giris("a", 17), surum="v7"))
        self.config = replace(self.config, timeout=30.0)
        self._baslat()
        self._bekle(lambda: self._acik() == {17: "a"})
        self.assertIn("kaynak: onbellek", self.cikti.getvalue())


class EskiKuyrukCokGirisTests(unittest.TestCase):
    """Eski tek pinli ajanın kuyruğa bıraktığı kayıt, çok girişli düzende de aynen gider."""

    def test_eski_satir_ve_yeni_giris_kaydi_birlikte_gider(self):
        with tempfile.TemporaryDirectory() as klasor:
            db = Path(klasor) / "machine_events.sqlite3"
            eski = {"idempotency_key": "ESKI-1", "token": "t", "quantity_delta": 1, "counter": {"mode": "pulse"},
                    "gpio": {"bcm": 27}}
            with sqlite3.connect(db) as conn:
                conn.execute(
                    "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, idempotency_key TEXT UNIQUE NOT NULL, "
                    "payload TEXT NOT NULL, created_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, "
                    "last_error TEXT NOT NULL DEFAULT '')"
                )
                conn.execute("INSERT INTO events (idempotency_key, payload, created_at) VALUES (?, ?, ?)",
                             ("ESKI-1", json.dumps(eski), "2026-11-20T10:00:00+00:00"))
            kuyruk = PersistentQueue(db)
            with contextlib.redirect_stdout(io.StringIO()):
                enqueue_measurement(_taban(), kuyruk, delta=1.0, input_code="a")
            dur = threading.Event()
            gonderilen = []

            class Oturum:
                def post(self, url, json, timeout):  # noqa: A002
                    gonderilen.append(json)
                    if len(gonderilen) == 2:
                        dur.set()
                    return types.SimpleNamespace(status_code=201, text="{}", headers={})

            with mock.patch.object(alca_pi_agent.requests, "Session", Oturum), \
                    contextlib.redirect_stdout(io.StringIO()):
                sender_loop(_taban(), kuyruk, dur)
            self.assertEqual([g["idempotency_key"] for g in gonderilen][0], "ESKI-1")
            self.assertNotIn("input", gonderilen[0])
            self.assertIsNone(gonderilen[0]["measured_by_version"])
            self.assertEqual(gonderilen[0]["gpio"], {"bcm": 27})
            self.assertEqual(gonderilen[1]["input"], "a")
            self.assertIsNone(kuyruk.peek())


class TeshisCokPinTests(unittest.TestCase):
    """diagnose_gpio.py: birden çok pin; önbellekteki girişler; tek pin eskisi gibi."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.klasor = Path(self._tmp.name)
        self.env = self.klasor / "alca-pi-agent.env"
        self.queue_db = self.klasor / "machine_events.sqlite3"
        self.env.write_text(
            f"ALCA_DEVICE_TOKEN={GIZLI_TOKEN}\nALCA_GPIO_BCM=27\nALCA_PULSE_REARM_SECONDS=0.3\n"
            f"ALCA_QUEUE_DB={self.queue_db}\n",
            encoding="utf-8",
        )
        self.dosya = diagnose_gpio.ayar_dosyasini_oku(self.env)

    @staticmethod
    def _args(**degerler):
        temel = dict(pin=None, pull_up=None, edge=None, min_active=None, rearm=None, max_active=None,
                     min_interval=None, cihaz_ayari=None)
        temel.update(degerler)
        return argparse.Namespace(**temel)

    def _onbellek(self, *girisler):
        write_config_cache(config_cache_path(self.queue_db), GIZLI_TOKEN, _govde(*girisler))

    def _girisler(self, args=None):
        args = args or self._args()
        with contextlib.redirect_stdout(io.StringIO()):
            return diagnose_gpio.cihaz_girisleri(diagnose_gpio.cihaz_ayari_yolu(args, self.dosya), self.dosya)

    def test_onbellek_yoksa_tek_pin_eskisi_gibi(self):
        args = self._args()
        ayarlar = diagnose_gpio.izlenecek_pinler(args, self.dosya, self._girisler(args))
        self.assertEqual(len(ayarlar), 1)
        beklenen = diagnose_gpio.ayarlari_belirle(args, self.dosya)
        self.assertEqual({k: ayarlar[0][k] for k in beklenen}, beklenen)
        self.assertEqual(ayarlar[0]["pin"], 27)

    def test_onbellekteki_butun_girisler_kendi_ayariyla(self):
        self._onbellek(_giris("a", 17), _giris("b", 22, pulse_edge="falling", pulse_min_active_seconds=0.05),
                       _giris("c", 23, "duration", duration_active_level="low"))
        ayarlar = diagnose_gpio.izlenecek_pinler(self._args(), self.dosya, self._girisler())
        self.assertEqual([(a["kod"], a["pin"], a["mod"]) for a in ayarlar],
                         [("a", 17, "pulse"), ("b", 22, "pulse"), ("c", 23, "duration")])
        self.assertEqual((ayarlar[0]["edge"], ayarlar[0]["rearm"]), ("rising", 0.3))  # ayar dosyasından
        self.assertEqual((ayarlar[1]["edge"], ayarlar[1]["min_active"]), ("falling", 0.05))  # agent_params
        self.assertEqual(ayarlar[2]["edge"], "falling")  # süre girişi: aktif seviye low
        # Komut satırı hepsini ezer; --pin yalnız o pinleri, girişse girişin ayarıyla.
        ayarlar = diagnose_gpio.izlenecek_pinler(self._args(pin=[22, 5], min_active=0.1), self.dosya, self._girisler())
        self.assertEqual([(a["kod"], a["pin"], a["edge"], a["min_active"]) for a in ayarlar],
                         [("b", 22, "falling", 0.1), (None, 5, "rising", 0.1)])

    def test_ayar_dosyasi_yoksa_ya_da_baska_cihazinsa_onbellek_okunmaz(self):
        self._onbellek(_giris("a", 17))
        self.assertIsNone(diagnose_gpio.cihaz_ayari_yolu(self._args(), None))
        baska = dict(self.dosya, ALCA_DEVICE_TOKEN="baska")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(diagnose_gpio.cihaz_girisleri(diagnose_gpio.cihaz_ayari_yolu(self._args(), baska), baska))

    def test_is_sayisi_pinlere_dagitilir(self):
        self.assertEqual(diagnose_gpio.is_sayilarini_dagit(None, 2), [None, None])
        self.assertEqual(diagnose_gpio.is_sayilarini_dagit([0], 3), [0, 0, 0])
        self.assertEqual(diagnose_gpio.is_sayilarini_dagit([20, 80], 2), [20, 80])
        with self.assertRaises(SystemExit):
            diagnose_gpio.is_sayilarini_dagit([20, 80], 3)
        self.assertEqual(diagnose_gpio._pin_arg("17, 22"), [17, 22])
        self.assertEqual(diagnose_gpio._is_sayisi_arg("21"), [21])
        with self.assertRaises(argparse.ArgumentTypeError):
            diagnose_gpio._pin_arg("40")

    def test_uctan_uca_iki_pin(self):
        self._onbellek(_giris("a", 17), _giris("c", 23, "duration"))
        saat = [0.0]
        bitis = 62.0
        sinyaller = {17: _kopmali_sinyal, 23: lambda an: 5.0 <= an < 15.0 or 30.0 <= an < 40.0}

        class SahtePin:
            def __init__(self, pin, pull_up=False):
                self.pin = pin

            @property
            def value(self):
                return int(sinyaller[self.pin](saat[0]))

        class SahteZaman:
            @staticmethod
            def monotonic():
                return saat[0]

            @staticmethod
            def sleep(sure):
                saat[0] = round(saat[0] + sure, 6)
                if saat[0] > bitis:
                    raise KeyboardInterrupt

        argv = ["diagnose_gpio.py", "--ayar-dosyasi", str(self.env), "--is-sayisi", "21"]
        cikti = io.StringIO()
        with mock.patch.object(diagnose_gpio, "DigitalInputDevice", SahtePin), \
                mock.patch.object(diagnose_gpio, "time", SahteZaman), \
                mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(cikti):
            self.assertEqual(diagnose_gpio.main(), 0)
        metin = cikti.getvalue()
        self.assertIn("Cihaz cok girisli", metin)
        self.assertIn("[a GPIO17] GPIO17 izleniyor vurus girisi", metin)
        self.assertIn("[c GPIO23] GPIO23 izleniyor sure girisi", metin)
        self.assertEqual(metin.count("[a GPIO17]   -> AJAN SAYARDI"), 21)
        self.assertEqual(metin.count("[c GPIO23]   -> AJAN KAYDEDERDI"), 2)
        a_ozeti = metin[metin.index("=== [a GPIO17]"):metin.index("=== [c GPIO23]")]
        self.assertIn("Ajan MEVCUT ayarla DOGRU sayiyor (21)", a_ozeti)
        c_ozeti = metin[metin.index("=== [c GPIO23]"):]
        self.assertIn("Ajan bu ayarla 2 calisma donemi kaydederdi, toplam 20.0 sn", c_ozeti)
        self.assertNotIn("ONERILEN", c_ozeti)
        self.assertNotIn(GIZLI_TOKEN, metin)


class CokGirisBelgesiTests(unittest.TestCase):
    def test_readme_bolumu_ve_alanlar(self):
        metin = (BURASI / "README.md").read_text(encoding="utf-8")
        self.assertTrue("\n## Çok girişli (çok portlu) cihaz\n" in metin, "README'de çok girişli cihaz bölümü yok")
        bolum = metin.split("\n## Çok girişli (çok portlu) cihaz\n", 1)[1].split("\n## ", 1)[0]
        for anahtar in AGENT_PARAMS:
            with self.subTest(anahtar=anahtar):
                self.assertIn(f"`{anahtar}`", bolum)
        for gerekli in ("Girişler", "diagnose_gpio.py", "ALCA_CONFIG_REFRESH_SECONDS", "machine_events.sqlite3.config.json"):
            with self.subTest(gerekli=gerekli):
                self.assertIn(gerekli, bolum)
        alanlar = metin.split("## Ajanın gönderdiği alanlar", 1)[1].split("\n## ", 1)[0]
        self.assertIn("`input`", alanlar)

    def test_ornek_env_yenileme_araligi(self):
        self.assertEqual(_env_ornegi()["ALCA_CONFIG_REFRESH_SECONDS"], "300")
        with _ortam():
            self.assertEqual(load_config().config_refresh_seconds, 300.0)


# ---------------------------------------------------------------------------
# Pull-up ve okunan seviye (26.11.2026, Vakum-1)
#
# gpiozero DigitalInputDevice(pin, pull_up=True) seviyeyi TERS verir: pin GND'de
# (kontak kapalı) value 1, boşta 0. Ajan value'yu okur; kenar/seviye bu okunan
# değere göredir. Belge kontak pin–GND için kontak tipini ayırmadan pull_up=true +
# falling diyordu: NO kontakta ters, NC kontakta doğru. Ajan geriye uyum için
# DEĞİŞMEDİ, uyarılar kanıtla çıkar; belge/sihirbaz/diagnose/CRM düzeltildi.
# ---------------------------------------------------------------------------


def _gercek_gpiozero():
    """Gerçek gpiozero ve MockFactory; kurulu değilse (None, None).

    Bu dosya en üstte gpiozero yerine boş bir modül koyar (Pi dışında ajan içe
    aktarılabilsin diye). Gerçeği, yer tutucuyu geçici kaldırıp alır ve yer
    tutucuyu geri koyar: öbür testler etkilenmez. Testler gerçeği
    ``mock.patch.dict(sys.modules, ...)`` ile yalnız kendi süreleri boyunca takar.
    """
    yer_tutucu = sys.modules.get("gpiozero")
    if yer_tutucu is not None and getattr(yer_tutucu, "__file__", None):
        gercek = yer_tutucu
    else:
        sys.modules.pop("gpiozero", None)
        try:
            gercek = importlib.import_module("gpiozero")
        except ImportError:
            gercek = None
        finally:
            if yer_tutucu is not None:
                sys.modules["gpiozero"] = yer_tutucu
    if gercek is None:
        return None, None
    with mock.patch.dict(sys.modules, {"gpiozero": gercek}):
        mock_modulu = importlib.import_module("gpiozero.pins.mock")
    return gercek, mock_modulu.MockFactory


GPIOZERO, MOCK_FACTORY = _gercek_gpiozero()


class _KuruKontak:
    """Pin ile GND arasındaki kuru röle kontağı (gerçek gpiozero MockFactory pini).

    ``kapali(an)`` True iken pin GND'ye çekilir (fiziksel LOW); açıkken pull-up
    pini 3,3 V'ta tutar (fiziksel HIGH). Sanal saat ilerledikçe pin sürülür.
    """

    def __init__(self, kontaklar, saat):
        self.kontaklar = kontaklar
        self.saat = saat
        self.cihazlar = {}

    def DigitalInputDevice(self, pin, pull_up=False):  # noqa: N802 (gpiozero adı)
        cihaz = GPIOZERO.DigitalInputDevice(pin, pull_up=pull_up)
        self.cihazlar[pin] = cihaz
        self.sur()
        return cihaz

    def sur(self):
        for pin, cihaz in self.cihazlar.items():
            if cihaz.closed:
                continue
            if self.kontaklar[pin](self.saat[0]):
                cihaz.pin.drive_low()
            else:
                cihaz.pin.drive_high()


class _KontakliDurdurma(_SanalDurdurma):
    def __init__(self, saat, bitis, kontak, **kwargs):
        super().__init__(saat, bitis, **kwargs)
        self.kontak = kontak

    def wait(self, sure):
        bitti = super().wait(sure)
        self.kontak.sur()
        return bitti


@unittest.skipUnless(GPIOZERO is not None, "gpiozero kurulu degil (Pi'de python3-gpiozero; yerelde pip install gpiozero)")
class PullUpGercekGpiozeroTests(unittest.TestCase):
    """Gerçek gpiozero (MockFactory) + gerçek ölçüm kodu (run_pulse_mode / run_duration_mode)."""

    def setUp(self):
        self._sys = mock.patch.dict(sys.modules, {"gpiozero": GPIOZERO})
        self._sys.start()
        self.addCleanup(self._sys.stop)
        onceki = GPIOZERO.Device.pin_factory
        GPIOZERO.Device.pin_factory = MOCK_FACTORY()
        self.addCleanup(setattr, GPIOZERO.Device, "pin_factory", onceki)
        self.addCleanup(lambda: GPIOZERO.Device.pin_factory.reset())
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.saat = [0.0]
        self.kuyruk = PersistentQueue(Path(self._tmp.name) / "q.sqlite3", boot_id="t", monotonic=lambda: self.saat[0])

    def _calistir(self, config, kapali, bitis):
        kontak = _KuruKontak({config.gpio_bcm: kapali}, self.saat)
        cikti = io.StringIO()
        kos = alca_pi_agent.run_duration_mode if config.measurement_mode == "duration" else alca_pi_agent.run_pulse_mode
        with mock.patch.object(alca_pi_agent, "DigitalInputDevice", kontak.DigitalInputDevice), \
                mock.patch.object(alca_pi_agent, "time", _SahteZaman(self.saat)), \
                contextlib.redirect_stdout(cikti):
            kos(config, self.kuyruk, _KontakliDurdurma(self.saat, bitis, kontak))
        return cikti.getvalue()

    def _kayitlar(self):
        with sqlite3.connect(self.kuyruk.db_path) as conn:
            return [json.loads(s[0]) for s in conn.execute("SELECT payload FROM events ORDER BY id")]

    def test_pull_up_seviyeyi_ters_verir(self):
        """Saha olgusu: pull_up=True iken boşta 0, pin GND'de 1 (gpiozero active_state=False)."""
        cihaz = GPIOZERO.DigitalInputDevice(22, pull_up=True)
        self.addCleanup(cihaz.close)
        self.assertEqual(cihaz.value, 0)          # boşta: fiziksel HIGH
        self.assertTrue(cihaz.pin.state)
        cihaz.pin.drive_low()                      # kontak kapandı: fiziksel LOW
        self.assertEqual(cihaz.value, 1)
        cihaz.pin.drive_high()
        self.assertEqual(cihaz.value, 0)
        duz = GPIOZERO.DigitalInputDevice(23, pull_up=False)
        self.addCleanup(duz.close)
        self.assertEqual(duz.value, 0)
        duz.pin.drive_high()
        self.assertEqual(duz.value, 1)            # pull-up kapalı: okunan = fiziksel

    # Vakum-1 gibi: işler arası uzun bekleme (30+ sn), kontak her işte 0,5 sn kapanır.
    UZUN_BOSLUK = staticmethod(_vurus(5.0, 40.0, 80.0, aktif=0.5))

    def test_kuru_kontak_pull_up_rising_her_isi_sayar(self):
        config = _taban(gpio_bcm=22, pull_up=True, pulse_edge="rising", poll_interval_seconds=0.01)
        cikti = self._calistir(config, self.UZUN_BOSLUK, 100.0)
        kayitlar = self._kayitlar()
        self.assertEqual(len(kayitlar), 3)
        for kayit in kayitlar:
            self.assertAlmostEqual(kayit["pulse"]["active_seconds"], 0.5, delta=0.02)
        self.assertNotIn("active_too_long", cikti)
        self.assertNotIn("UYARI: pull_up", cikti)

    def test_kuru_kontak_pull_up_falling_boslugu_sayar_uzun_bosluk_duser(self):
        """Eski belgedeki ayar: boşluk 'aktif' sanılır, max_active'ten uzun boşlukta vuruş düşer.
        Davranış geriye uyum için korunur; ajan açılışta uyarır."""
        config = _taban(gpio_bcm=22, pull_up=True, pulse_edge="falling", poll_interval_seconds=0.01)
        cikti = self._calistir(config, self.UZUN_BOSLUK, 100.0)
        self.assertEqual(self._kayitlar(), [])
        self.assertEqual(cikti.count("pulse ignored reason=active_too_long"), 2)
        self.assertIn("UYARI: pull_up=true ile pulse_edge=falling", cikti)
        self.assertIn("dogrusu rising", cikti)

    def test_nc_kontak_pull_up_falling_kisa_acilmalari_sayar_uyarmaz(self):
        """Vakum-1 (26.11 akşam): NC kontak boşta kapalı (1 okunur), her işte ~7 ms açılır (0).
        pull_up + falling burada DOĞRU; açılışta boşta 1 okunduğu için uyarı yazılmaz."""
        acilir = lambda an: any(bas <= an < bas + 0.007 for bas in (2.0, 5.0, 9.0))  # noqa: E731
        config = _taban(gpio_bcm=22, pull_up=True, pulse_edge="falling", pulse_min_active_seconds=0.003,
                        poll_interval_seconds=0.001, pulse_max_active_seconds=3600)
        cikti = self._calistir(config, lambda an: not acilir(an), 12.0)
        kayitlar = self._kayitlar()
        self.assertEqual(len(kayitlar), 3)
        for kayit in kayitlar:
            self.assertAlmostEqual(kayit["pulse"]["active_seconds"], 0.007, delta=0.0015)
        self.assertNotIn("UYARI", cikti)

    def test_kisa_boslukta_falling_eskisi_gibi_boslugu_sayar(self):
        """Geriye uyum: kısa boşluklu makinede pull_up + falling bugün de sayıyordu
        (boşluğu); güncelleme bu sayımı değiştirmez."""
        sinyal = _vurus(1.0, 3.0, 5.0, 7.0, aktif=0.3)
        falling = self._calistir(_taban(gpio_bcm=22, pull_up=True, pulse_edge="falling", poll_interval_seconds=0.01),
                                 sinyal, 10.0)
        bosluklar = self._kayitlar()
        self.assertEqual(len(bosluklar), 3)        # 1,3-3,0 / 3,3-5,0 / 5,3-7,0
        for kayit in bosluklar:
            self.assertAlmostEqual(kayit["pulse"]["active_seconds"], 1.7, delta=0.02)
        self.assertIn("UYARI: pull_up=true", falling)

    def test_sure_pull_up_high_calismayi_low_durmayi_olcer(self):
        calisma = lambda an: 10.0 <= an < 40.0 or 70.0 <= an < 75.0  # noqa: E731 (kontak kapalı = çalışıyor)
        high = self._calistir(
            _taban(gpio_bcm=22, pull_up=True, measurement_mode="duration", duration_active_level="high",
                   poll_interval_seconds=0.01), calisma, 90.0)
        sureler = [k["duration"]["seconds"] for k in self._kayitlar()]
        self.assertEqual(len(sureler), 2)
        self.assertAlmostEqual(sureler[0], 30.0, delta=0.05)
        self.assertAlmostEqual(sureler[1], 5.0, delta=0.05)
        self.assertNotIn("UYARI: pull_up", high)

        with sqlite3.connect(self.kuyruk.db_path) as conn:
            conn.execute("DELETE FROM events")
        self.saat[0] = 0.0
        GPIOZERO.Device.pin_factory.reset()
        low = self._calistir(
            _taban(gpio_bcm=22, pull_up=True, measurement_mode="duration", duration_active_level="low",
                   poll_interval_seconds=0.01), calisma, 90.0)
        sureler = [k["duration"]["seconds"] for k in self._kayitlar()]
        self.assertEqual(len(sureler), 1)          # 40-70: makinenin DURDUĞU süre
        self.assertAlmostEqual(sureler[0], 30.0, delta=0.05)
        self.assertIn("UYARI: pull_up=true ile duration_active_level=low", low)


class SeviyeUyarisiTests(unittest.TestCase):
    """Uyarı kuralı tek kaynak (alca_pi_agent.seviye_uyarisi); okuma değişmedi."""

    def test_yalniz_pull_up_ve_aktif_sifirda_uyarir(self):
        self.assertIsNone(alca_pi_agent.seviye_uyarisi(False, False))
        self.assertIsNone(alca_pi_agent.seviye_uyarisi(False, True))
        self.assertIsNone(alca_pi_agent.seviye_uyarisi(True, True))
        self.assertIsNone(alca_pi_agent.seviye_uyarisi(True, pulse_active_level("both")))
        vurus = alca_pi_agent.seviye_uyarisi(True, pulse_active_level("falling"))
        self.assertIn("pulse_edge=falling", vurus)
        self.assertIn("dogrusu rising", vurus)
        self.assertIn("kontak kapali (pin GND'de) = 1", vurus)
        self.assertIn("yalniz NC (normalde kapali) kontakta dogrudur", vurus)
        sure = alca_pi_agent.seviye_uyarisi(True, False, "duration")
        self.assertIn("duration_active_level=low", sure)
        self.assertIn("dogrusu high", sure)
        # Kanıt: pin açılışta boşta 1 okunuyorsa (NC) uyarı yok; 0 okunuyorsa uyarı + kanıt.
        self.assertIsNone(alca_pi_agent.seviye_uyarisi(True, False, initial=True))
        self.assertIsNone(alca_pi_agent.seviye_uyarisi(True, False, "duration", initial=True))
        self.assertIn("Pin su an 0 (aktif) okunuyor", alca_pi_agent.seviye_uyarisi(True, False, initial=False))

    def test_okuma_degismedi(self):
        """Geriye uyum: kenarın anlamı aynı (pull_up'tan bağımsız); ajan value'yu çevirmez."""
        self.assertIs(pulse_active_level("rising"), True)
        self.assertIs(pulse_active_level("falling"), False)
        kaynak = (BURASI / "alca_pi_agent.py").read_text(encoding="utf-8")
        self.assertEqual(kaynak.count("DigitalInputDevice(config.gpio_bcm, pull_up=config.pull_up)"), 2)
        # Süre girişi value'yu doğrudan, vuruş girişi önce okuyup (kısa titreşim yakalama
        # açıksa uzatarak) besler; ikisinde de value çevrilmez.
        self.assertEqual(kaynak.count("detector.feed(bool(pin.value), "), 1)
        self.assertEqual(kaynak.count("deger = bool(pin.value)"), 1)
        self.assertNotIn("not pin.value", kaynak)

    def test_diagnose_acilis_satirlari(self):
        ayar = {"pull_up": True, "edge": "rising"}
        satirlar = diagnose_gpio.seviye_satirlari(ayar, active_level=True, sure_modu=False, initial=False)
        self.assertEqual(len(satirlar), 1)
        self.assertIn("value TERS okunur", satirlar[0])
        ters = diagnose_gpio.seviye_satirlari(
            {"pull_up": True, "edge": "falling"}, active_level=False, sure_modu=False, initial=False)
        metin = "\n".join(ters)
        self.assertIn("UYARI: pull_up=true ile pulse_edge=falling", metin)
        self.assertIn("Pin su an 0 (aktif) okunuyor", metin)
        self.assertNotIn("Not: pin su an AKTIF", metin)  # aynı kanıt iki kez yazılmaz
        # NC kontak: boşta 1 okunur, pull_up + falling doğru; yalnız açıklama.
        nc = diagnose_gpio.seviye_satirlari(
            {"pull_up": True, "edge": "falling"}, active_level=False, sure_modu=False, initial=True)
        self.assertEqual(len(nc), 1)
        self.assertIn("NC kontakta falling/low", nc[0])
        # Pull-up kapalıyken açıklama yok; boşta aktif okunuyorsa yine not düşülür.
        duz = diagnose_gpio.seviye_satirlari(
            {"pull_up": False, "edge": "rising"}, active_level=True, sure_modu=True, initial=True)
        self.assertEqual(len(duz), 1)
        self.assertIn("duration_active_level=low", duz[0])

    def test_diagnose_ozet_satirlari(self):
        ayar = {"pull_up": True, "edge": "falling", "max_active": 10.0}
        metin = "\n".join(diagnose_gpio.seviye_ozeti_satirlari(ayar, active_level=False, sure_modu=False, takili=2))
        self.assertIn("UYARI: pull_up=true", metin)
        self.assertIn("ters kenari kalicilastirir", metin)
        # Düşen vuruş yoksa kanıt yok: NC kurulum özette uyarı görmez.
        self.assertEqual(diagnose_gpio.seviye_ozeti_satirlari(ayar, active_level=False, sure_modu=False), [])
        self.assertIn("'Aktif cok uzun' diye sayilmayan vurus: 2 (max_active=10 sn)", metin)
        dogru = {"pull_up": True, "edge": "rising", "max_active": 10.0}
        self.assertEqual(diagnose_gpio.seviye_ozeti_satirlari(dogru, active_level=True, sure_modu=False), [])
        takili = "\n".join(diagnose_gpio.seviye_ozeti_satirlari(dogru, active_level=True, sure_modu=False, takili=1))
        self.assertIn("pulse_edge=falling (ALCA_PULSE_EDGE)", takili)
        self.assertIn("ALCA_PULSE_MAX_ACTIVE_SECONDS en uzun gercek isten uzun olmali", takili)

    def test_diagnose_takili_vurusu_sayar(self):
        ayar = {"pull_up": True, "edge": "falling", "min_active": 0.02, "rearm": 0.2, "max_active": 10.0,
                "min_interval": 0.2}

        class Pin:
            value = 0

        pin = Pin()
        with mock.patch.object(diagnose_gpio, "time", types.SimpleNamespace(monotonic=lambda: saat[0])), \
                contextlib.redirect_stdout(io.StringIO()):
            saat = [0.0]
            iz = diagnose_gpio.PinIzleyici(ayar, pin, debounce=0.005, baslangic=0.0)
            for an, deger in ((0.0, 1), (0.5, 1), (1.0, 0), (1.5, 0), (20.0, 1), (20.5, 1)):
                saat[0] = an
                pin.value = deger
                iz.oku()
        self.assertEqual(iz.takili, 1)
        self.assertEqual(iz.ajan_sayisi, 0)


class PullUpBelgesiTests(unittest.TestCase):
    """Belge, sihirbaz ve örnek ayar: pull-up açıkken rising / high."""

    def test_readme_kontak_gnd_icin_rising_der(self):
        metin = (BURASI / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("takılır. Ayar: `ALCA_PULL_UP=true`, `ALCA_PULSE_EDGE=falling`", metin)
        self.assertIn("kontakta ayar: `ALCA_PULL_UP=true`, `ALCA_PULSE_EDGE=rising`", metin)
        self.assertIn("| NC kontak (normalde kapalı, işte açılır)", metin)
        self.assertIn("\n## Pull-up ve okunan seviye\n", metin)
        self.assertNotIn('"pulse_edge": "falling", "pull_up": true', metin)

    def test_sihirbaz_eski_yanlis_uyariyi_tasimaz(self):
        metin = (BURASI / "install.sh").read_text(encoding="utf-8")
        self.assertNotIn('[ "$pull_up" = "true" ] && [ "$pulse_edge" = "rising" ]', metin)
        self.assertNotIn("bosta pin 1", metin)
        # Kontak tipini sihirbaz bilemez: mevcut ayarı kendiliğinden çevirmez (NC'de falling doğru).
        self.assertNotIn('edge_onerisi="rising"', metin)
        self.assertIn("yalniz NC (normalde kapali, iste acilan) kontakta dogrudur", metin)

    def test_sihirbaz_pull_up_falling_korur_ve_nc_notu_yazar(self):
        """write_env_file'ı gerçekten koşar: pull_up=true + falling Enter'la korunur (NC'de doğru),
        sihirbaz NO/NC farkını yazar; eski yanlış 'uyusmaz' uyarısı yok."""
        if shutil.which("bash") is None:
            self.skipTest("bash yok")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            env = tmp / "alca-pi-agent.env"
            env.write_text(
                "ALCA_CRM_URL=https://ornek.test\nALCA_DEVICE_TOKEN=tok\nALCA_GPIO_BCM=22\nALCA_PULL_UP=true\n"
                "ALCA_MEASUREMENT_MODE=pulse\nALCA_PULSE_EDGE=falling\n", encoding="utf-8")
            cevaplar = tmp / "cevaplar"
            cevaplar.write_text("\n" * 40, encoding="utf-8")
            sahte = tmp / "bin"
            sahte.mkdir()
            (sahte / "sudo").write_text('#!/usr/bin/env bash\nexec "$@"\n', encoding="utf-8")
            (sahte / "sudo").chmod(0o755)
            betik = (
                f'set -euo pipefail; source <(sed -n "/^current_env_value()/,/^}}/p;/^sayi_kucuk_mu()/,/^}}/p;'
                f'/^ask_default()/,/^}}/p;/^ask_number()/,/^}}/p;/^ask_choice()/,/^}}/p;/^env_quote()/,/^}}/p;'
                f'/^write_env_file()/,/^}}/p;/^ARALIK_ONERISI_AWK=/p" {BURASI / "install.sh"}); '
                f'ENV_FILE={env}; SORU_TTY={cevaplar}; SORU_FD=9; YENI_KUYRUK_KLASORU={tmp}/; write_env_file'
            )
            sonuc = subprocess.run(
                ["bash", "-c", betik], capture_output=True, text=True, timeout=30,
                env={**os.environ, "PATH": f"{sahte}:{os.environ.get('PATH', '')}"},
            )
            self.assertEqual(sonuc.returncode, 0, sonuc.stdout + sonuc.stderr)
            yazilan = env.read_text(encoding="utf-8")
        self.assertIn("ALCA_PULL_UP=true\n", yazilan)
        self.assertIn("ALCA_PULSE_EDGE=falling\n", yazilan)
        self.assertIn("yalniz NC (normalde kapali, iste acilan) kontakta dogrudur", sonuc.stdout)
        self.assertNotIn("uyusmaz", sonuc.stdout + sonuc.stderr)
        self.assertNotIn("UYARI", sonuc.stderr)

    def test_ornek_env_ters_okumayi_anlatir(self):
        metin = (BURASI / "alca-pi-agent.env.example").read_text(encoding="utf-8")
        self.assertIn("Pull-up acikken ajan seviyeyi TERS okur", metin)
        self.assertEqual(_env_ornegi()["ALCA_PULL_UP"], "false")  # öndeğer değişmedi


if __name__ == "__main__":
    unittest.main()


class KisaTitresimYakalamaTests(unittest.TestCase):
    """27.11.2026 kilit açma makinesi: bir iş, yoklamanın göremediği (alt-milisaniye)
    titreşimlerden oluşur; aralarında 7 sn'ye varan kesinti olur. Kesmeyle yakalanan her
    titreşim ``pulse_capture_seconds`` uzatılır; ``pulse_rearm_seconds``'tan kısa boşluklu
    titreşimler TEK iş sayılır. Ayar kapalıyken (0) okuma eskisi gibidir."""

    #: Bir iş: 21 sn'ye yayılmış 8 titreşim (sahadaki ölçüm), ikinci iş 40 sn sonra.
    IS_1 = (11.504, 16.206, 23.140, 26.004, 26.334, 31.751, 32.477, 32.558)
    IS_2 = tuple(an + 60.0 for an in IS_1)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def _olc(self, config, bitis=120.0):
        saat = [0.0]
        titresimler = sorted(self.IS_1 + self.IS_2)
        pinler = []

        class SahtePin:
            """Yoklamada hep boşta (1); titreşim yalnız kenar geri çağrısıyla görülür."""

            def __init__(self, *args, **kwargs):
                self.when_deactivated = None
                self.when_activated = None
                self.sira = 0
                pinler.append(self)

            @property
            def value(self):
                while self.sira < len(titresimler) and titresimler[self.sira] <= saat[0]:
                    self.sira += 1
                    if self.when_deactivated:
                        self.when_deactivated()
                return 1

            def close(self):
                pass

        class SahteZaman:
            @staticmethod
            def monotonic():
                return saat[0]

        class SanalDurdurma:
            def is_set(self):
                return saat[0] >= bitis

            def wait(self, sure):
                saat[0] = round(saat[0] + sure, 6)
                return self.is_set()

        kuyruk = PersistentQueue(Path(self._tmp.name) / "kenar.sqlite3", boot_id="test", monotonic=lambda: saat[0])
        cikti = io.StringIO()
        with mock.patch.object(alca_pi_agent, "DigitalInputDevice", SahtePin), \
                mock.patch.object(alca_pi_agent, "time", SahteZaman), contextlib.redirect_stdout(cikti):
            alca_pi_agent.run_pulse_mode(config, kuyruk, SanalDurdurma())
        with sqlite3.connect(kuyruk.db_path) as conn:
            kayitlar = [json.loads(satir[0]) for satir in conn.execute("SELECT payload FROM events ORDER BY id")]
        return kayitlar, cikti.getvalue()

    def _ayar(self, **kw):
        temel = dict(crm_url="https://ornek.test", device_token="test", pull_up=True, pulse_edge="falling",
                     poll_interval_seconds=0.01, pulse_min_active_seconds=0.001, pulse_rearm_seconds=10.0,
                     pulse_max_active_seconds=3600.0, pulse_min_interval_seconds=2.0)
        temel.update(kw)
        return Config(**temel)

    def test_kesik_titresimler_tek_is_sayilir(self):
        kayitlar, cikti = self._olc(self._ayar(pulse_capture_seconds=0.05))
        self.assertEqual(len(kayitlar), 2)
        self.assertIn("capture=0.05s", cikti)

    def test_yakalama_kapaliyken_yoklama_titresimi_gormez(self):
        kayitlar, cikti = self._olc(self._ayar())
        self.assertEqual(kayitlar, [])
        self.assertNotIn("capture=", cikti)

    def test_bosluk_rearmdan_uzunsa_ayri_is(self):
        # rearm 5 sn: iş içindeki 6,9 sn'lik kesinti işi böler (bu yüzden rearm en uzun kesintiden uzun olmalı).
        kayitlar, _ = self._olc(self._ayar(pulse_capture_seconds=0.05, pulse_rearm_seconds=5.0))
        self.assertGreater(len(kayitlar), 2)

    def test_yakalayici_uzatir_ve_aktif_ornek_de_isaretler(self):
        an = [0.0]
        y = alca_pi_agent.KenarYakalayici(False, 0.05, saat=lambda: an[0])
        self.assertTrue(y.deger(True, 0.0))
        y.isaretle()
        self.assertFalse(y.deger(True, 0.01))
        self.assertTrue(y.deger(True, 0.06))
        self.assertFalse(y.deger(False, 1.0))
        self.assertFalse(y.deger(True, 1.04))
        self.assertTrue(y.deger(True, 1.06))
        self.assertEqual(y.yakalanan, 1)

    def test_en_kisa_is_kisa_cevrimi_saymaz_uzun_isi_sayar(self):
        # 02.12.2026 kilit açma: işten bağımsız 0,1 sn'lik tek sinyal kapı sayılmasın; gerçek iş 26-36 sn.
        degerler, uyarilar = parse_agent_params({"pulse_min_cycle_seconds": 3})
        self.assertEqual((degerler, uyarilar), ({"pulse_min_cycle_seconds": 3.0}, []))
        d = PulseCycleDetector(active_level=True, min_active_seconds=0.0, rearm_seconds=2.0,
                               max_active_seconds=3600.0, min_interval_seconds=0.0, min_cycle_seconds=3.0)
        olaylar = []
        for t, v in ((0, 0), (5, 1), (5.05, 1), (5.1, 0), (7.2, 0),          # tek kısa sinyal: 0,1 sn
                     (20, 1), (20.05, 1), (21, 0), (22.5, 1), (22.55, 1),     # iş: 10 sn, iç kesinti 1,5 sn
                     (30, 0), (32.1, 0)):
            sonuc = d.feed(bool(v), float(t))
            if sonuc:
                olaylar.append((sonuc["accepted"], sonuc.get("reason"), round(sonuc["active_seconds"], 1)))
        self.assertEqual(olaylar, [(False, "too_short", 0.1), (True, None, 10.0)])
        # Öndeğer (0) eski davranış: kısa sinyal de sayılır.
        d0 = PulseCycleDetector(active_level=True, min_active_seconds=0.0, rearm_seconds=2.0,
                                max_active_seconds=3600.0, min_interval_seconds=0.0)
        sonuclar = [d0.feed(bool(v), float(t)) for t, v in ((0, 0), (5, 1), (5.05, 1), (5.1, 0), (7.2, 0))]
        self.assertEqual([s["accepted"] for s in sonuclar if s], [True])

    def test_agent_params_ile_gelir(self):
        degerler, uyarilar = parse_agent_params({"pulse_capture_seconds": 0.05})
        self.assertEqual(degerler, {"pulse_capture_seconds": 0.05})
        self.assertEqual(uyarilar, [])
