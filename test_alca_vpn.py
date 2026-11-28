#!/usr/bin/env python3
"""alca_vpn.py (uzaktan erişim yardımcısı) birim testleri.

Ağa ve gerçek komutlara ÇIKILMAZ: CRM sahte oturumdur (``SahteOturum``), ``wg`` ve
``systemctl`` sahte çalıştırıcıdır (``SahteKomut``), bütün dosyalar geçici bir
köktedir. ``subprocess.run`` her testte hata verecek şekilde yamalıdır: biri
yanlışlıkla gerçek komuta giderse test düşer. Her koşunun çıktısında cihaz
tokenı ve gizli anahtar aranır (``kos``): hiçbir testte görünmemeli.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import socket
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

for _ad, _alanlar in (
    ("requests", {"RequestException": Exception, "Session": object}),
    ("gpiozero", {"DigitalInputDevice": object}),
):
    if _ad not in sys.modules:
        _modul = types.ModuleType(_ad)
        for _alan, _deger in _alanlar.items():
            setattr(_modul, _alan, _deger)
        sys.modules[_ad] = _modul

import alca_pi_agent  # noqa: E402
import alca_vpn  # noqa: E402

BURASI = Path(__file__).resolve().parent
TOKEN = "cihaz-token-gizli-0123456789abcdef"
SAHTE_GIZLI = base64.b64encode(bytes(range(32))).decode()
ESKI_GIZLI = base64.b64encode(bytes(range(100, 132))).decode()
SUNUCU_ACIK = base64.b64encode(b"S" * 32).decode()
SSH_GOVDE = "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
BASKA_SSH_GOVDE = "AAAAC3NzaC1lZDI1NTE5AAAAIBaskaBirAnahtarBaskaBirAnahtarBaskaBirAnah"
SSH_ANAHTARI = f"ssh-ed25519 {SSH_GOVDE} alca-vpn"
ISTENEN_SSH_SATIRI = (
    'from="10.88.0.1",no-agent-forwarding,no-X11-forwarding,no-port-forwarding '
    f"ssh-ed25519 {SSH_GOVDE} alca-vpn"
)
YABANCI_SATIR = "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ yonetici@dizustu"


def sahte_acik(gizli: str) -> str:
    """wg pubkey yerine: gizliden belirlenimli 44 karakterlik açık anahtar."""
    return base64.b64encode(hashlib.sha256(gizli.encode()).digest()).decode()


def aktif_govde(**degisiklik):
    govde = {
        "state": "active",
        "address": "10.88.0.11/32",
        "server_public_key": SUNUCU_ACIK,
        "endpoint": "203.0.113.10:51820",
        "allowed_ips": "10.88.0.1/32",
        "keepalive": 25,
        "ssh_public_key": SSH_ANAHTARI,
    }
    govde.update(degisiklik)
    return govde


def kapali_govde(durum):
    return {"state": durum, "address": None, "server_public_key": SUNUCU_ACIK,
            "endpoint": "203.0.113.10:51820", "allowed_ips": "10.88.0.1/32", "keepalive": 25,
            "ssh_public_key": SSH_ANAHTARI}


BEKLENEN_CONF = (
    "# AL-CA ERP uzaktan erisim. alca_vpn.py CRM'in verdigi degerlerle yazar;\n"
    "# elle degisiklik sonraki calismada (5 dk) geri alinir.\n"
    "[Interface]\n"
    f"PrivateKey = {SAHTE_GIZLI}\n"
    "Address = 10.88.0.11/32\n"
    "\n"
    "[Peer]\n"
    f"PublicKey = {SUNUCU_ACIK}\n"
    "Endpoint = 203.0.113.10:51820\n"
    "AllowedIPs = 10.88.0.1/32\n"
    "PersistentKeepalive = 25\n"
)


class SahteYanit:
    def __init__(self, kod, govde=None, metin=None):
        self.status_code = kod
        self.text = metin if metin is not None else json.dumps(govde)


class SahteOturum:
    """requests.Session yerine. Son yanıt tükenince tekrarlanır."""

    def __init__(self, *yanitlar):
        self.yanitlar = list(yanitlar)
        self.istekler = []

    def post(self, url, json=None, timeout=None):  # noqa: A002 (requests imzası)
        self.istekler.append({"url": url, "json": json, "timeout": timeout})
        yanit = self.yanitlar.pop(0) if len(self.yanitlar) > 1 else self.yanitlar[0]
        if isinstance(yanit, BaseException):
            raise yanit
        return yanit


class SahteKomut:
    """wg ve systemctl yerine. systemd durumu ``aktif`` / ``etkin`` kümelerinde."""

    DEGISTIREN = {"enable", "disable", "start", "stop", "restart"}

    def __init__(self, *, wg_var=True, aktif=(), etkin=(), genkey=None):
        self.wg_var = wg_var
        self.aktif = set(aktif)
        self.etkin = set(etkin)
        self.genkey = genkey or (lambda: subprocess.CompletedProcess(["wg", "genkey"], 0, SAHTE_GIZLI + "\n", ""))
        self.basarisiz: set[tuple[str, ...]] = set()
        self.cagrilar: list[list[str]] = []
        self.girdiler: list[str | None] = []

    @staticmethod
    def _ad(birim):
        return birim[: -len(".service")] if birim.endswith(".service") else birim

    def var_mi(self, ad):
        return self.wg_var if ad == "wg" else True

    def degistirenler(self):
        return [c for c in self.cagrilar if c[0] == "systemctl" and c[1] in self.DEGISTIREN]

    def __call__(self, args, girdi=None):
        args = list(args)
        self.cagrilar.append(args)
        self.girdiler.append(girdi)
        if tuple(args) in self.basarisiz:
            return subprocess.CompletedProcess(args, 1, "", "sahte hata")
        if args == ["wg", "genkey"]:
            return self.genkey()
        if args == ["wg", "pubkey"]:
            return subprocess.CompletedProcess(args, 0, sahte_acik(girdi.strip()) + "\n", "")
        if args[0] != "systemctl":
            raise AssertionError(f"beklenmeyen komut: {args}")
        komut = args[1]
        simdi = "--now" in args
        birimler = [self._ad(a) for a in args[2:] if not a.startswith("--")]
        if komut == "is-active":
            return subprocess.CompletedProcess(args, 0 if any(b in self.aktif for b in birimler) else 3, "", "")
        if komut == "is-enabled":
            return subprocess.CompletedProcess(args, 0 if any(b in self.etkin for b in birimler) else 1, "", "")
        for birim in birimler:
            if komut == "enable":
                self.etkin.add(birim)
                if simdi:
                    self.aktif.add(birim)
            elif komut == "disable":
                self.etkin.discard(birim)
                if simdi:
                    self.aktif.discard(birim)
            elif komut in {"start", "restart"}:
                self.aktif.add(birim)
            elif komut == "stop":
                self.aktif.discard(birim)
            else:
                raise AssertionError(f"beklenmeyen systemctl: {args}")
        return subprocess.CompletedProcess(args, 0, "", "")


class VpnTestTabani(unittest.TestCase):
    def setUp(self):
        gecici = tempfile.TemporaryDirectory()
        self.addCleanup(gecici.cleanup)
        self.kok = Path(gecici.name)
        self.yollar = alca_vpn.Yollar(self.kok)
        self.ortam = {"ALCA_CRM_URL": "https://crm.example.test/", "ALCA_DEVICE_TOKEN": TOKEN, "ALCA_HTTP_TIMEOUT": "7"}
        self.komut = SahteKomut(aktif={"ssh"}, etkin={"ssh"})
        for hedef in ("subprocess.run", "subprocess.Popen"):
            yama = mock.patch(hedef, side_effect=AssertionError(f"gercek komut calistirilmamali ({hedef})"))
            yama.start()
            self.addCleanup(yama.stop)
        self.oturum = None
        self.cikti = ""

    def kos(self, *yanitlar, oturum=None):
        self.oturum = oturum or SahteOturum(*yanitlar)
        cikis, hata = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(cikis), contextlib.redirect_stderr(hata):
            kod = alca_vpn.calistir(ortam=self.ortam, kok=self.kok, komut=self.komut, oturum=self.oturum)
        self.cikti = cikis.getvalue() + hata.getvalue()
        self.hata_ciktisi = hata.getvalue()
        gizliler = [TOKEN, SAHTE_GIZLI, ESKI_GIZLI]
        for gizli in gizliler:
            self.assertNotIn(gizli, self.cikti, "jeton ya da gizli anahtar çıktıya yazılmamalı")
        for istek in self.oturum.istekler:
            govde = json.dumps(istek["json"])
            for gizli in (SAHTE_GIZLI, ESKI_GIZLI):
                self.assertNotIn(gizli, govde, "gizli anahtar Pi'den çıkmamalı")
        return kod

    def mod(self, yol):
        return stat.S_IMODE(yol.stat().st_mode)

    def anahtar_koy(self, gizli=SAHTE_GIZLI):
        # wireguard-tools paketi klasörü 700 kurar (gevşek izin ayrı testte).
        self.yollar.wireguard.mkdir(parents=True)
        self.yollar.wireguard.chmod(0o700)
        self.yollar.anahtar.write_text(gizli + "\n")
        self.yollar.anahtar.chmod(0o600)

    def calisan_tunel(self):
        """Önceki çalışmadan kalan açık tünel: anahtar, conf, wg-quick etkin ve çalışıyor."""
        self.anahtar_koy()
        self.yollar.conf.write_text(BEKLENEN_CONF)
        self.yollar.conf.chmod(0o600)
        self.komut.aktif.add(alca_vpn.WG_BIRIMI)
        self.komut.etkin.add(alca_vpn.WG_BIRIMI)

    def kok_goruntusu(self):
        sonuc = {}
        for yol in sorted(self.kok.rglob("*")):
            ad = str(yol.relative_to(self.kok))
            if yol.is_file():
                durum = yol.stat()
                sonuc[ad] = (yol.read_bytes(), self.mod(yol), durum.st_ino, durum.st_mtime_ns)
            else:
                sonuc[ad] = ("klasor", self.mod(yol))
        return sonuc


class AnahtarTestleri(VpnTestTabani):
    def test_anahtar_yoksa_uretilir_600_ve_yalniz_acik_anahtar_gider(self):
        self.assertEqual(self.kos(SahteYanit(200, kapali_govde("pending"))), 0)
        self.assertEqual(self.yollar.anahtar.read_text(), SAHTE_GIZLI + "\n")
        self.assertEqual(self.mod(self.yollar.anahtar), 0o600)
        self.assertEqual(self.mod(self.yollar.wireguard), 0o700)
        self.assertEqual(self.komut.cagrilar.count(["wg", "genkey"]), 1)
        self.assertEqual(self.oturum.istekler[0]["json"]["public_key"], sahte_acik(SAHTE_GIZLI))
        self.assertIn("Yeni WireGuard anahtari uretildi", self.cikti)
        self.assertEqual([p.name for p in self.yollar.wireguard.iterdir()], ["alca.key"], "geçici dosya kalmaz")

    def test_mevcut_anahtar_yeniden_kullanilir(self):
        self.anahtar_koy(ESKI_GIZLI)
        once = self.yollar.anahtar.stat()
        for _ in range(2):
            self.assertEqual(self.kos(SahteYanit(200, kapali_govde("pending"))), 0)
        self.assertNotIn(["wg", "genkey"], self.komut.cagrilar)
        self.assertEqual(self.yollar.anahtar.read_text(), ESKI_GIZLI + "\n")
        self.assertEqual(self.yollar.anahtar.stat().st_mtime_ns, once.st_mtime_ns)
        self.assertEqual(self.oturum.istekler[0]["json"]["public_key"], sahte_acik(ESKI_GIZLI))
        self.assertEqual(self.komut.girdiler[self.komut.cagrilar.index(["wg", "pubkey"])], ESKI_GIZLI + "\n")

    def test_gevsek_izinli_anahtar_600_yapilir(self):
        self.anahtar_koy(ESKI_GIZLI)
        self.yollar.anahtar.chmod(0o644)
        self.yollar.wireguard.chmod(0o755)
        self.assertEqual(self.kos(SahteYanit(200, kapali_govde("pending"))), 0)
        self.assertEqual(self.mod(self.yollar.anahtar), 0o600)
        self.assertEqual(self.mod(self.yollar.wireguard), 0o700)

    def test_bozuk_anahtar_dosyasina_dokunulmaz_istek_gitmez(self):
        self.yollar.wireguard.mkdir(parents=True)
        self.yollar.anahtar.write_text("bu bir anahtar degil\n")
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 1)
        self.assertEqual(self.yollar.anahtar.read_text(), "bu bir anahtar degil\n")
        self.assertEqual(self.oturum.istekler, [])
        self.assertNotIn(["wg", "genkey"], self.komut.cagrilar)
        self.assertIn("WireGuard anahtari degil", self.cikti)

    def test_genkey_hatasinda_stdout_yazilmaz_dosya_olusmaz(self):
        self.komut.genkey = lambda: subprocess.CompletedProcess(["wg", "genkey"], 1, SAHTE_GIZLI + "\n", "wg: hata")
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 1)
        self.assertFalse(self.yollar.anahtar.exists())
        self.assertIn("wg genkey basarisiz (kod 1): wg: hata", self.cikti)
        self.assertEqual(self.oturum.istekler, [])


class IstekTestleri(VpnTestTabani):
    def test_istek_govdesi_sozlesmedeki_alanlar(self):
        self.komut.aktif.clear()
        self.kos(SahteYanit(200, kapali_govde("pending")))
        istek = self.oturum.istekler[0]
        self.assertEqual(istek["url"], "https://crm.example.test/api/production/pi/vpn/")
        self.assertEqual(istek["timeout"], 7.0)
        self.assertEqual(istek["json"], {
            "token": TOKEN,
            "public_key": sahte_acik(SAHTE_GIZLI),
            "hostname": socket.gethostname(),
            "agent_version": alca_pi_agent.AGENT_VERSION,
            "ssh_active": False,
        })
        self.assertEqual(alca_pi_agent.AGENT_VERSION, "2026.11.28")
        self.assertIn(["systemctl", "is-active", "--quiet", "ssh.service", "ssh.socket"], self.komut.cagrilar)

    def test_ssh_calisiyorsa_ssh_active_true(self):
        self.kos(SahteYanit(200, kapali_govde("pending")))
        self.assertIs(self.oturum.istekler[0]["json"]["ssh_active"], True)

    def test_eski_onekli_ayarla_calisir(self):
        self.ortam = {"UDAR_CRM_URL": "https://eski.example.test", "UDAR_DEVICE_TOKEN": TOKEN}
        self.assertEqual(self.kos(SahteYanit(200, kapali_govde("pending"))), 0)
        istek = self.oturum.istekler[0]
        self.assertEqual(istek["url"], "https://eski.example.test/api/production/pi/vpn/")
        self.assertEqual(istek["json"]["token"], TOKEN)
        self.assertEqual(istek["timeout"], alca_vpn.VARSAYILAN_ZAMAN_ASIMI)

    def test_wg_yoksa_tek_satir_uyari_cikis_0(self):
        self.komut = SahteKomut(wg_var=False)
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        self.assertEqual(len(self.cikti.strip().splitlines()), 1)
        self.assertIn("wg komutu yok", self.cikti)
        self.assertEqual(self.oturum.istekler, [])
        self.assertEqual(self.komut.cagrilar, [])
        self.assertEqual(list(self.kok.iterdir()), [])

    def test_ayarsiz_pi_istek_atmaz_cikis_0(self):
        for ortam in ({}, {"ALCA_CRM_URL": "https://crm.example.test"},
                      {"ALCA_CRM_URL": "https://crm.example.test", "ALCA_DEVICE_TOKEN": "PASTE_DEVICE_TOKEN_HERE"}):
            with self.subTest(ortam=ortam):
                self.ortam = ortam
                self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
                self.assertEqual(self.oturum.istekler, [])
                self.assertFalse(self.yollar.anahtar.exists())

    def test_gecersiz_zaman_asimi_ondegere_duser(self):
        self.ortam["ALCA_HTTP_TIMEOUT"] = "bes"
        self.kos(SahteYanit(200, kapali_govde("pending")))
        self.assertEqual(self.oturum.istekler[0]["timeout"], alca_vpn.VARSAYILAN_ZAMAN_ASIMI)
        self.assertIn("ALCA_HTTP_TIMEOUT gecersiz", self.cikti)


class AktifTestleri(VpnTestTabani):
    def test_active_conf_yazar_ve_tuneli_acar(self):
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        self.assertEqual(self.yollar.conf.read_text(), BEKLENEN_CONF)
        self.assertEqual(self.mod(self.yollar.conf), 0o600)
        self.assertEqual(self.mod(self.yollar.wireguard), 0o700)
        self.assertEqual(self.komut.degistirenler(), [
            ["systemctl", "enable", "wg-quick@alca"],
            ["systemctl", "start", "wg-quick@alca"],
        ])
        self.assertIn("wg-quick@alca", self.komut.aktif)
        self.assertIn("wg-quick@alca", self.komut.etkin)
        self.assertIn("VPN durum=active adres=10.88.0.11/32", self.cikti)
        self.assertEqual(sorted(p.name for p in self.yollar.wireguard.iterdir()), ["alca.conf", "alca.key"])

    def test_ayni_yanitta_conf_yeniden_yazilmaz_tunel_yeniden_baslamaz(self):
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        once = self.kok_goruntusu()
        self.komut.cagrilar.clear()
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        self.assertEqual(self.kok_goruntusu(), once, "dosyalara (conf, anahtar, authorized_keys) dokunulmaz")
        self.assertEqual(self.komut.degistirenler(), [])
        self.assertNotIn("yazildi", self.cikti)

    def test_degisen_yanitta_conf_yazilir_ve_tunel_yeniden_baslar(self):
        self.calisan_tunel()
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde(endpoint="198.51.100.7:51999", keepalive=15))), 0)
        conf = self.yollar.conf.read_text()
        self.assertIn("Endpoint = 198.51.100.7:51999\n", conf)
        self.assertIn("PersistentKeepalive = 15\n", conf)
        self.assertEqual(self.komut.degistirenler(), [["systemctl", "restart", "wg-quick@alca"]])

    def test_elle_degistirilmis_conf_geri_yazilir(self):
        self.calisan_tunel()
        self.yollar.conf.write_text(BEKLENEN_CONF + "PostUp = elle eklenmis\n")
        self.yollar.conf.chmod(0o644)
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        self.assertEqual(self.yollar.conf.read_text(), BEKLENEN_CONF)
        self.assertEqual(self.mod(self.yollar.conf), 0o600)
        self.assertEqual(self.komut.degistirenler(), [["systemctl", "restart", "wg-quick@alca"]])

    def test_durmus_tunel_conf_degismeden_yeniden_baslatilir(self):
        self.calisan_tunel()
        self.komut.aktif.discard(alca_vpn.WG_BIRIMI)
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        self.assertEqual(self.komut.degistirenler(), [["systemctl", "start", "wg-quick@alca"]])

    def test_ssh_calismiyorsa_etkinlestirilir_ve_baslatilir(self):
        self.komut.aktif.clear()
        self.komut.etkin.clear()
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        self.assertIn(["systemctl", "enable", "--now", "ssh"], self.komut.cagrilar)
        self.assertIn("SSH servisi calismiyordu; etkinlestirildi ve baslatildi", self.cikti)

    def test_ssh_calisiyorsa_dokunulmaz(self):
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        self.assertFalse([c for c in self.komut.degistirenler() if "ssh" in c])

    def test_tunel_baslamazsa_cikis_1_ve_hata_yazilir(self):
        self.komut.basarisiz.add(("systemctl", "start", "wg-quick@alca"))
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 1)
        self.assertIn("HATA: systemctl start wg-quick@alca basarisiz", self.hata_ciktisi)
        self.assertEqual(self.yollar.conf.read_text(), BEKLENEN_CONF)

    def test_gecersiz_yanit_hicbir_sey_yazmaz(self):
        bozuklar = {
            "satir sonu ile conf'a sizma": aktif_govde(address="10.88.0.11/32\nPostUp = rm -rf /"),
            "adres yok": aktif_govde(address=None),
            "sunucu anahtari bozuk": aktif_govde(server_public_key="kisa"),
            "uc nokta portsuz": aktif_govde(endpoint="203.0.113.10"),
            "uc noktada satir sonu": aktif_govde(endpoint="203.0.113.10:51820\n[Peer]"),
            "allowed_ips bozuk": aktif_govde(allowed_ips="hepsi"),
            "allowed_ips butun trafik": aktif_govde(allowed_ips="0.0.0.0/0"),
            "allowed_ips genis ag": aktif_govde(allowed_ips="10.88.0.0/24"),
            "allowed_ips iki adres": aktif_govde(allowed_ips="10.88.0.1/32, 10.88.0.2/32"),
            "allowed_ips genel adres": aktif_govde(allowed_ips="8.8.8.8/32"),
            "adres genis ag": aktif_govde(address="10.88.0.11/24"),
            "keepalive metin": aktif_govde(keepalive="25; PostUp=x"),
            "bilinmeyen durum": aktif_govde(state="acik"),
        }
        for ad, govde in bozuklar.items():
            with self.subTest(ad):
                self.setUp()
                self.assertEqual(self.kos(SahteYanit(200, govde)), 1)
                self.assertFalse(self.yollar.conf.exists())
                self.assertFalse(self.yollar.authorized_keys.exists())
                self.assertEqual(self.komut.degistirenler(), [])
                self.assertIn("hicbir sey degistirilmedi", self.cikti)


class KapaliTestleri(VpnTestTabani):
    def test_pending_ve_disabled_tuneli_durdurur_conf_siler_anahtar_kalir(self):
        for durum in ("pending", "disabled"):
            with self.subTest(durum=durum):
                self.setUp()
                self.calisan_tunel()
                self.assertEqual(self.kos(SahteYanit(200, kapali_govde(durum))), 0)
                self.assertEqual(self.komut.degistirenler(), [["systemctl", "disable", "--now", "wg-quick@alca"]])
                self.assertNotIn("wg-quick@alca", self.komut.aktif)
                self.assertNotIn("wg-quick@alca", self.komut.etkin)
                self.assertFalse(self.yollar.conf.exists())
                self.assertEqual(self.yollar.anahtar.read_text(), SAHTE_GIZLI + "\n")
                self.assertIn(f"VPN durum={durum}", self.cikti)
                self.assertFalse(self.yollar.authorized_keys.exists(), "kapalıyken SSH anahtarı eklenmez")

    def test_ilk_kayit_pending_hicbir_birime_dokunmaz(self):
        self.komut.aktif.clear()
        self.assertEqual(self.kos(SahteYanit(200, kapali_govde("pending"))), 0)
        self.assertEqual(self.komut.degistirenler(), [], "SSH de açılmaz")
        self.assertIn("Erisimi ac", self.cikti)

    def test_durdurulamazsa_conf_silinmez(self):
        self.calisan_tunel()
        self.komut.basarisiz.add(("systemctl", "disable", "--now", "wg-quick@alca"))
        self.assertEqual(self.kos(SahteYanit(200, kapali_govde("disabled"))), 1)
        self.assertEqual(self.yollar.conf.read_text(), BEKLENEN_CONF, "wg-quick down conf'u okur")


class HataTestleri(VpnTestTabani):
    def test_404_sessizce_hicbir_sey_yapmaz(self):
        self.calisan_tunel()
        once = self.kok_goruntusu()
        self.assertEqual(self.kos(SahteYanit(404, metin="<h1>Not Found</h1>")), 0)
        self.assertEqual(self.cikti, "")
        self.assertEqual(self.kok_goruntusu(), once)
        self.assertEqual(self.komut.degistirenler(), [])
        self.assertIn("wg-quick@alca", self.komut.aktif)

    def test_ag_ve_sunucu_hatasinda_cikis_1_tunel_korunur(self):
        durumlar = {
            "baglanti": (ConnectionError(f"https://crm.example.test token={TOKEN} ulasilamadi"), "baglanti hatasi"),
            "403": (SahteYanit(403, metin="{}"), "HTTP 403"),
            "500 jetonu geri yansitir": (SahteYanit(500, metin=f"hata: {TOKEN}"), "HTTP 500"),
            "json degil": (SahteYanit(200, metin="<html>"), "cevap JSON degil"),
            "nesne degil": (SahteYanit(200, metin="[1, 2]"), "cevap bir nesne degil"),
        }
        for ad, (yanit, beklenen) in durumlar.items():
            with self.subTest(ad):
                self.setUp()
                self.calisan_tunel()
                once = self.kok_goruntusu()
                self.assertEqual(self.kos(yanit), 1)
                self.assertIn(beklenen, self.hata_ciktisi)
                self.assertIn("hicbir sey degistirilmedi", self.hata_ciktisi)
                self.assertEqual(self.kok_goruntusu(), once)
                self.assertEqual(self.komut.degistirenler(), [])
                self.assertIn("wg-quick@alca", self.komut.aktif)

    def test_jeton_mesajda_gecse_de_gizlenir(self):
        self.kos(oturum=SahteOturum(ConnectionError(f"jeton={TOKEN}")))
        self.assertIn("jeton=***", self.cikti)


class SshTestleri(VpnTestTabani):
    def test_ssh_satiri_ilk_kez_eklenir_obur_satirlar_korunur(self):
        self.yollar.ssh_klasoru.mkdir(parents=True, mode=0o755)
        self.yollar.authorized_keys.write_text(YABANCI_SATIR)  # sonunda satır sonu yok
        self.yollar.authorized_keys.chmod(0o644)
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        self.assertEqual(self.yollar.authorized_keys.read_text(), f"{YABANCI_SATIR}\n{ISTENEN_SSH_SATIRI}\n")
        self.assertEqual(self.mod(self.yollar.ssh_klasoru), 0o700)
        self.assertEqual(self.mod(self.yollar.authorized_keys), 0o600)
        self.assertIn("SSH yonetim anahtari eklendi", self.cikti)

    def test_dosya_yoksa_olusturulur_700_600(self):
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        self.assertEqual(self.yollar.authorized_keys.read_text(), ISTENEN_SSH_SATIRI + "\n")
        self.assertEqual(self.mod(self.yollar.ssh_klasoru), 0o700)
        self.assertEqual(self.mod(self.yollar.authorized_keys), 0o600)
        self.assertEqual(list(self.yollar.ssh_klasoru.iterdir()), [self.yollar.authorized_keys])

    def test_ikinci_kosuda_tekrar_eklenmez(self):
        for _ in range(3):
            self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        self.assertEqual(self.yollar.authorized_keys.read_text().count("alca-vpn"), 1)

    def test_farkli_anahtar_degistirilmez_uyari_yazilir(self):
        self.yollar.ssh_klasoru.mkdir(parents=True)
        ilk = ISTENEN_SSH_SATIRI.replace(SSH_GOVDE, BASKA_SSH_GOVDE)
        self.yollar.authorized_keys.write_text(f"{YABANCI_SATIR}\n{ilk}\n")
        once = self.yollar.authorized_keys.read_text()
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        self.assertEqual(self.yollar.authorized_keys.read_text(), once)
        self.assertIn("sabitlenen anahtardan FARKLI", self.hata_ciktisi)
        self.assertIn("DEGISTIRILMEDI", self.hata_ciktisi)
        self.assertIn("vpn-ssh-yenile", self.hata_ciktisi)

    def test_ayni_anahtar_farkli_kaynak_adres_de_degistirilmez(self):
        self.yollar.ssh_klasoru.mkdir(parents=True)
        eski = ISTENEN_SSH_SATIRI.replace('from="10.88.0.1"', 'from="10.77.0.1"')
        self.yollar.authorized_keys.write_text(eski + "\n")
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        self.assertEqual(self.yollar.authorized_keys.read_text(), eski + "\n")
        self.assertIn("ayni anahtar ama satir", self.hata_ciktisi)

    def test_yenile_dosyasi_bir_kez_yeniler_ve_silinir(self):
        self.yollar.ssh_klasoru.mkdir(parents=True)
        ilk = ISTENEN_SSH_SATIRI.replace(SSH_GOVDE, BASKA_SSH_GOVDE)
        self.yollar.authorized_keys.write_text(f"{ilk}\n{YABANCI_SATIR}\n")
        self.yollar.ssh_yenile.parent.mkdir(parents=True)
        self.yollar.ssh_yenile.write_text("")
        self.assertEqual(self.kos(SahteYanit(200, aktif_govde())), 0)
        self.assertEqual(self.yollar.authorized_keys.read_text(), f"{YABANCI_SATIR}\n{ISTENEN_SSH_SATIRI}\n")
        self.assertFalse(self.yollar.ssh_yenile.exists())
        self.assertIn("SSH yonetim anahtari yenilendi", self.cikti)

        # Bir kez: sunucu yine anahtar değiştirirse artık değiştirilmez.
        baska = aktif_govde(ssh_public_key=f"ssh-ed25519 {BASKA_SSH_GOVDE} alca-vpn")
        self.assertEqual(self.kos(SahteYanit(200, baska)), 0)
        self.assertEqual(self.yollar.authorized_keys.read_text(), f"{YABANCI_SATIR}\n{ISTENEN_SSH_SATIRI}\n")
        self.assertIn("DEGISTIRILMEDI", self.hata_ciktisi)

    def test_ssh_anahtari_bossa_authorized_keys_dokunulmaz(self):
        for bos in ("", None):
            with self.subTest(ssh_public_key=bos):
                self.setUp()
                self.assertEqual(self.kos(SahteYanit(200, aktif_govde(ssh_public_key=bos))), 0)
                self.assertFalse(self.yollar.ssh_klasoru.exists())
                self.assertTrue(self.yollar.conf.exists())

    def test_gecersiz_ssh_anahtari_eklenmez_tunel_yine_acilir(self):
        for bozuk in ("ssh-ed25519", "ssh-dss AAAAB3 eski", f"ssh-ed25519 {SSH_GOVDE}\nssh-rsa AAAA saldirgan"):
            with self.subTest(bozuk=bozuk):
                self.setUp()
                self.assertEqual(self.kos(SahteYanit(200, aktif_govde(ssh_public_key=bozuk))), 1)
                self.assertFalse(self.yollar.authorized_keys.exists())
                self.assertEqual(self.yollar.conf.read_text(), BEKLENEN_CONF)
                self.assertIn("wg-quick@alca", self.komut.aktif)

    def test_kaynak_adres_allowed_ipsten(self):
        self.assertEqual(alca_vpn.sunucu_kaynagi("10.88.0.1/32"), "10.88.0.1")
        self.assertEqual(alca_vpn.sunucu_kaynagi("10.88.0.1/32, 10.88.1.0/24"), "10.88.0.1,10.88.1.0/24")


class BirimDosyasiTestleri(unittest.TestCase):
    @staticmethod
    def _satirlar(ad):
        return [s.strip() for s in (BURASI / ad).read_text(encoding="utf-8").splitlines()
                if s.strip() and not s.lstrip().startswith("#")]

    def test_servis_sozlesmeye_uygun(self):
        satirlar = self._satirlar("alca-vpn.service")
        for beklenen in ("Type=oneshot", "User=root", "EnvironmentFile=/etc/alca-pi-agent.env",
                         "ExecStart=/usr/bin/python3 /opt/alca-pi-agent/alca_vpn.py"):
            with self.subTest(beklenen):
                self.assertIn(beklenen, satirlar)
        self.assertFalse([s for s in satirlar if s.startswith(("Restart=", "[Install]"))],
                         "zamanlayıcı başlatır; servis kendisi etkinleştirilmez")

    def test_zamanlayici_sozlesmeye_uygun(self):
        satirlar = self._satirlar("alca-vpn.timer")
        for beklenen in ("OnBootSec=30s", "OnUnitActiveSec=5min", "Persistent=true",
                         "Unit=alca-vpn.service", "WantedBy=timers.target"):
            with self.subTest(beklenen):
                self.assertIn(beklenen, satirlar)


if __name__ == "__main__":
    unittest.main()
