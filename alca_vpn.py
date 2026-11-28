#!/usr/bin/env python3
"""
AL-CA ERP Pi uzaktan erişim (WireGuard) yardımcısı.

``alca-vpn.timer`` bunu açılıştan 30 sn sonra ve sonra 5 dakikada bir root
olarak çalıştırır (``alca-vpn.service``, oneshot). Her çalışmada:

1. ``wg`` yoksa tek satır uyarı yazar ve çıkar (kurulum ``wireguard-tools``
   kurar). CRM adresi ya da cihaz tokenı yoksa da bir şey yapmaz.
2. Pi'nin WireGuard anahtarı ``/etc/wireguard/alca.key`` (600) yoksa
   ``wg genkey`` ile üretilir. GİZLİ ANAHTAR Pi'DEN ÇIKMAZ: CRM'e yalnız açık
   anahtar gider.
3. ``POST {ALCA_CRM_URL}/api/production/pi/vpn/`` ile cihaz tokenı, açık anahtar,
   makine adı, ajan sürümü ve SSH'nin çalışıp çalışmadığı bildirilir.
4. Cevap ``active`` ise ``/etc/wireguard/alca.conf`` (600) yazılır — içerik
   aynıysa dosyaya dokunulmaz, tünel yeniden başlatılmaz — ve
   ``wg-quick@alca`` etkin ve çalışır tutulur. SSH yönetim anahtarı ilk seferde
   sabitlenir (TOFU, ``ssh_anahtarini_isle``); SSH servisi çalışmıyorsa açılır.
5. Cevap ``pending`` ya da ``disabled`` ise tünel durdurulur, devre dışı
   bırakılır ve conf silinir. Anahtar KALIR (yeniden açılınca aynı kimlik).
6. ``404`` (sunucuda VPN kurulu değil): sessizce hiçbir şey yapılmaz.

Ortam: ``/etc/alca-pi-agent.env`` (``ALCA_CRM_URL``, ``ALCA_DEVICE_TOKEN``,
isteğe bağlı ``ALCA_HTTP_TIMEOUT``). Ayarlar ajanın yardımcısıyla okunur: eski
``UDAR_`` önekli anahtarlar da geçer.

Jeton ve gizli anahtar HİÇBİR çıktıya yazılmaz: her satır ``Gunluk``'ten geçer
ve ikisi de ``***`` olur; komut hatalarında yalnız stderr yazılır (``wg genkey``
stdout'u gizli anahtardır).

ÇIKIŞ KODU
- 0: iş tamam, yapılacak bir şey yok, sunucuda VPN yok (404), ``wg`` yok ya da
  Pi ayarsız. Bunlar hata değildir; birim her 5 dakikada "failed" görünmesin.
- 1: ağ/sunucu hatası (bağlantı, 403, 5xx, bozuk cevap) ya da yerel bir adım
  (dosya yazımı, systemctl) başarısız. Birim "failed" görünür
  (``systemctl status alca-vpn``, ``systemctl --failed``); zamanlayıcı bundan
  etkilenmez: OnUnitActiveSec= birimin son BAŞLATILDIĞI andan sayar ve başarısız
  oneshot'u 5 dakika sonra yine başlatır. Hata anında hiçbir şey sökülmez:
  açık tünel geçici bir ağ ya da CRM kesintisinde açık kalır; yalnız geçerli bir
  ``200`` cevabı tüneli açar ya da kapatır.

Sözleşme: ana depoda ``docs/uzaktan-erisim-sozlesmesi.md`` ("Pi tarafı").
Testler: ``test_alca_vpn.py`` (kök dizin ve komut çalıştırıcı enjekte edilir;
ağa ve gerçek systemctl'e çıkılmaz).
"""
from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

# Ajanın ayar yardımcıları (eski UDAR_ öneki, ENV_DOSYASI, AGENT_VERSION) yeniden
# kullanılır. Ajan modülü gpiozero'yu içe aktarır; bu betik pine dokunmaz, ama
# uzaktan erişim tam da GPIO kütüphanesi bozulmuş bir Pi'yi onarmak için gerekir.
# Bu yüzden gpiozero yüklenemezse yerine boş bir yer tutucu konur.
try:
    import gpiozero  # noqa: F401
except ImportError:
    _yer_tutucu = types.ModuleType("gpiozero")
    _yer_tutucu.DigitalInputDevice = object  # type: ignore[attr-defined]
    sys.modules["gpiozero"] = _yer_tutucu

import alca_pi_agent as ajan  # noqa: E402
import requests  # noqa: E402  (eksikse ajan modülü zaten anlaşılır mesajla çıkar)

ARABIRIM = "alca"
WG_BIRIMI = f"wg-quick@{ARABIRIM}"
# Raspberry Pi OS'ta ssh.service; soket etkinleştirmeli dağıtımlarda ssh.socket
# dinler ve ssh.service bağlantı gelene kadar durur. İkisinden biri yeter.
SSH_BIRIMLERI = ("ssh.service", "ssh.socket")
UC_NOKTA = "/api/production/pi/vpn/"
DURUMLAR = ("pending", "active", "disabled")
VARSAYILAN_ZAMAN_ASIMI = 10.0
VARSAYILAN_KEEPALIVE = 25

# authorized_keys satırının sonundaki işaret: bu satırı alca_vpn.py yazdı.
SSH_ISARETI = "alca-vpn"
SSH_SECENEKLERI = "no-agent-forwarding,no-X11-forwarding,no-port-forwarding"
SSH_TURLERI = frozenset({
    "ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com",
})
SSH_GOVDESI = re.compile(r"^[A-Za-z0-9+/]+={0,3}$")

# WireGuard anahtarı: 32 bayt, base64 ile 44 karakter.
WG_ANAHTARI = re.compile(r"^[A-Za-z0-9+/]{43}=$")
UC_ADRESI = re.compile(r"^(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+):(\d{1,5})$")


class VpnHatasi(Exception):
    """Bu çalışmada adımı bırakan, nedenini anlatan hata (jeton/gizli anahtar içermez)."""


@dataclass(frozen=True)
class Yollar:
    """Bütün yollar ``kok`` altında: üretimde ``/``, testlerde geçici klasör
    (install.sh'deki ALCA_KOK gibi)."""

    kok: Path

    @property
    def wireguard(self) -> Path:
        return self.kok / "etc/wireguard"

    @property
    def anahtar(self) -> Path:
        return self.wireguard / f"{ARABIRIM}.key"

    @property
    def conf(self) -> Path:
        return self.wireguard / f"{ARABIRIM}.conf"

    @property
    def ssh_klasoru(self) -> Path:
        return self.kok / "root/.ssh"

    @property
    def authorized_keys(self) -> Path:
        return self.ssh_klasoru / "authorized_keys"

    @property
    def ssh_yenile(self) -> Path:
        return self.kok / "etc/alca-pi-agent/vpn-ssh-yenile"


class SistemKomutu:
    """Gerçek komutlar. Testler aynı iki yöntemi taşıyan sahtesini verir."""

    zaman_asimi = 90.0

    def var_mi(self, ad: str) -> bool:
        return shutil.which(ad) is not None

    def __call__(self, args: Sequence[str], girdi: str | None = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                list(args), input=girdi, capture_output=True, text=True, timeout=self.zaman_asimi, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            # str(TimeoutExpired) komutu yazar, çıktıyı (ör. wg genkey) YAZMAZ.
            return subprocess.CompletedProcess(list(args), 127, "", f"{exc.__class__.__name__}: {exc}")


class Gunluk:
    """Her satır buradan geçer: kayıtlı gizli değerler ``***`` olur (journald'a da)."""

    def __init__(self) -> None:
        self._gizliler: list[str] = []

    def gizle(self, deger: str | None) -> None:
        if deger and deger not in self._gizliler:
            self._gizliler.append(deger)

    def _temiz(self, metin: str) -> str:
        for gizli in self._gizliler:
            metin = metin.replace(gizli, "***")
        return metin

    def bilgi(self, metin: str) -> None:
        print(self._temiz(metin), flush=True)

    def uyari(self, metin: str) -> None:
        print(self._temiz(metin), file=sys.stderr, flush=True)

    hata = uyari


# ---------------------------------------------------------------------------
# Dosya yardımcıları: yazım atomik (yarım dosya kalmaz), izinler umask'tan bağımsız.
# ---------------------------------------------------------------------------

def _oku(yol: Path) -> str | None:
    try:
        return yol.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _izni_esitle(yol: Path, mod: int) -> None:
    if yol.exists() and stat.S_IMODE(yol.stat().st_mode) != mod:
        os.chmod(yol, mod)


def klasor_hazirla(yol: Path, mod: int = 0o700) -> None:
    yol.mkdir(mode=mod, parents=True, exist_ok=True)
    _izni_esitle(yol, mod)


def atomik_yaz(yol: Path, icerik: str, mod: int = 0o600) -> None:
    """Aynı klasörde geçici dosyaya yazar, diske indirir, sonra tek adımda yerine koyar.

    Geçici dosya baştan ``mod`` izniyle açılır: gizli içerik hiçbir an başkasına
    okunur durmaz. Elektrik kesilirse ya eski ya yeni dosya kalır.
    """
    fd, gecici = tempfile.mkstemp(dir=str(yol.parent), prefix=f".{yol.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, mod)
        with os.fdopen(fd, "w", encoding="utf-8") as dosya:
            fd = -1
            dosya.write(icerik)
            dosya.flush()
            os.fsync(dosya.fileno())
        os.replace(gecici, yol)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(gecici)
        except FileNotFoundError:
            pass
        raise
    klasor_fd = os.open(str(yol.parent), os.O_RDONLY)
    try:
        os.fsync(klasor_fd)
    finally:
        os.close(klasor_fd)


# ---------------------------------------------------------------------------
# Komutlar
# ---------------------------------------------------------------------------

def _komut_hatasi(sonuc: subprocess.CompletedProcess) -> str:
    """Komut hatası metni. stdout BİLEREK yazılmaz (wg genkey'de gizli anahtardır)."""
    args = sonuc.args if isinstance(sonuc.args, (list, tuple)) else [str(sonuc.args)]
    ayrinti = (sonuc.stderr or "").strip().replace("\n", " ")[:200]
    return f"{' '.join(map(str, args))} basarisiz (kod {sonuc.returncode})" + (f": {ayrinti}" if ayrinti else "")


def birim_aktif_mi(komut: Any, *birimler: str) -> bool:
    """Birimlerden en az biri çalışıyorsa True (``systemctl is-active`` böyle döner)."""
    return komut(["systemctl", "is-active", "--quiet", *birimler]).returncode == 0


def birim_etkin_mi(komut: Any, birim: str) -> bool:
    return komut(["systemctl", "is-enabled", "--quiet", birim]).returncode == 0


def _uygula(komut: Any, g: Gunluk, args: list[str], basari: str) -> bool:
    sonuc = komut(args)
    if sonuc.returncode != 0:
        g.hata(f"HATA: {_komut_hatasi(sonuc)}")
        return False
    g.bilgi(basari)
    return True


# ---------------------------------------------------------------------------
# Anahtar
# ---------------------------------------------------------------------------

def _wg_anahtari_mi(metin: str) -> bool:
    if not WG_ANAHTARI.match(metin):
        return False
    try:
        return len(base64.b64decode(metin, validate=True)) == 32
    except (binascii.Error, ValueError):
        return False


def anahtari_hazirla(yollar: Yollar, komut: Any, g: Gunluk) -> str:
    """Gizli anahtarı döndürür; yoksa üretir. Var olan anahtara dokunulmaz.

    Bozuk (WireGuard anahtarı olmayan) dosya YENİDEN ÜRETİLMEZ: Pi'nin kimliği
    sessizce değişmesin, CRM'deki kayıt kendiliğinden "pending"e düşmesin.
    """
    klasor_hazirla(yollar.wireguard, 0o700)
    mevcut = (_oku(yollar.anahtar) or "").strip()
    if mevcut:
        if not _wg_anahtari_mi(mevcut):
            raise VpnHatasi(
                f"{yollar.anahtar} WireGuard anahtari degil; dosyaya dokunulmadi. Yeni kimlik "
                f"isteniyorsa dosyayi silin (CRM'de erisim yeniden onay bekler)"
            )
        _izni_esitle(yollar.anahtar, 0o600)
        return mevcut
    sonuc = komut(["wg", "genkey"])
    gizli = (sonuc.stdout or "").strip()
    if sonuc.returncode != 0 or not _wg_anahtari_mi(gizli):
        if sonuc.returncode == 0:
            raise VpnHatasi("wg genkey gecerli bir anahtar vermedi")
        raise VpnHatasi(_komut_hatasi(sonuc))
    g.gizle(gizli)
    atomik_yaz(yollar.anahtar, gizli + "\n", 0o600)
    g.bilgi(f"Yeni WireGuard anahtari uretildi: {yollar.anahtar} (gizli anahtar bu Pi'den cikmaz)")
    return gizli


def acik_anahtar(komut: Any, gizli: str) -> str:
    sonuc = komut(["wg", "pubkey"], girdi=gizli + "\n")
    acik = (sonuc.stdout or "").strip()
    if sonuc.returncode != 0:
        raise VpnHatasi(_komut_hatasi(sonuc))
    if not _wg_anahtari_mi(acik):
        raise VpnHatasi("wg pubkey gecerli bir acik anahtar vermedi")
    return acik


# ---------------------------------------------------------------------------
# Sunucu
# ---------------------------------------------------------------------------

def sunucuya_sor(oturum: Any, url: str, istek: Mapping[str, Any], zaman_asimi: float) -> dict[str, Any] | None:
    """CRM cevabının gövdesi; ``None`` = 404 (sunucuda VPN kurulu değil)."""
    try:
        cevap = oturum.post(url, json=dict(istek), timeout=zaman_asimi)
    except Exception as exc:  # noqa: BLE001 (requests.RequestException ve beklenmeyen her şey)
        raise VpnHatasi(f"baglanti hatasi: {exc.__class__.__name__}: {exc}") from None
    kod = getattr(cevap, "status_code", None)
    if kod == 404:
        return None
    if kod == 403:
        raise VpnHatasi(
            "HTTP 403: CRM bu cihaz tokenini tanimiyor (ALCA_DEVICE_TOKEN ve CRM'de cihazin aktif oldugunu kontrol edin)"
        )
    metin = str(getattr(cevap, "text", "") or "")
    if not isinstance(kod, int) or not 200 <= kod < 300:
        raise VpnHatasi(f"HTTP {kod}: {metin[:200]}")
    try:
        govde = json.loads(metin)
    except ValueError:
        raise VpnHatasi("cevap JSON degil") from None
    if not isinstance(govde, dict):
        raise VpnHatasi("cevap bir nesne degil")
    return govde


@dataclass(frozen=True)
class VpnAyari:
    address: str
    server_public_key: str
    endpoint: str
    allowed_ips: str
    keepalive: int
    ssh_public_key: str


def _metin_alani(govde: Mapping[str, Any], ad: str) -> str:
    deger = govde.get(ad)
    if not isinstance(deger, str) or not deger.strip():
        raise VpnHatasi(f"cevapta '{ad}' yok ya da bos")
    return deger.strip()


def ayari_oku(govde: Mapping[str, Any]) -> VpnAyari:
    """``state=active`` cevabını doğrular. Conf dosyasına giden her değer ayrıştırılıp
    yeniden yazılır: satır sonu ya da fazladan alan conf'a sızamaz."""
    try:
        adres = str(ipaddress.ip_interface(_metin_alani(govde, "address")))
    except ValueError:
        raise VpnHatasi("cevaptaki 'address' gecerli bir IP/onek degil") from None

    sunucu_anahtari = _metin_alani(govde, "server_public_key")
    if not _wg_anahtari_mi(sunucu_anahtari):
        raise VpnHatasi("cevaptaki 'server_public_key' WireGuard anahtari degil")

    uc = _metin_alani(govde, "endpoint")
    eslesme = UC_ADRESI.match(uc)
    if not eslesme or not 1 <= int(eslesme.group(1)) <= 65535:
        raise VpnHatasi("cevaptaki 'endpoint' adres:port degil")

    try:
        aglar = [ipaddress.ip_network(parca.strip(), strict=False)
                 for parca in _metin_alani(govde, "allowed_ips").split(",")]
    except ValueError:
        raise VpnHatasi("cevaptaki 'allowed_ips' gecerli ag listesi degil") from None
    # Sözleşme: Pi YALNIZ sunucunun tek (özel) adresine yönlenir. Daha geniş bir ağ (ör. 0.0.0.0/0)
    # kabul edilseydi sunucu ele geçirildiğinde Pi'nin bütün trafiği tünele çekilebilirdi.
    if len(aglar) != 1 or aglar[0].num_addresses != 1 or not aglar[0].network_address.is_private:
        raise VpnHatasi("cevaptaki 'allowed_ips' tek ozel adres (/32) degil; tunel acilmadi")
    if ipaddress.ip_interface(adres).network.num_addresses != 1 or not ipaddress.ip_interface(adres).ip.is_private:
        raise VpnHatasi("cevaptaki 'address' tek ozel adres (/32) degil; tunel acilmadi")

    keepalive = govde.get("keepalive", VARSAYILAN_KEEPALIVE)
    if keepalive is None:
        keepalive = VARSAYILAN_KEEPALIVE
    if isinstance(keepalive, bool) or not isinstance(keepalive, int) or not 0 <= keepalive <= 65535:
        raise VpnHatasi("cevaptaki 'keepalive' 0-65535 arasi tam sayi degil")

    ssh = govde.get("ssh_public_key") or ""
    return VpnAyari(
        address=adres,
        server_public_key=sunucu_anahtari,
        endpoint=uc,
        allowed_ips=", ".join(str(ag) for ag in aglar),
        keepalive=keepalive,
        ssh_public_key=ssh.strip() if isinstance(ssh, str) else "",
    )


def conf_metni(gizli: str, ayar: VpnAyari) -> str:
    return (
        "# AL-CA ERP uzaktan erisim. alca_vpn.py CRM'in verdigi degerlerle yazar;\n"
        "# elle degisiklik sonraki calismada (5 dk) geri alinir.\n"
        "[Interface]\n"
        f"PrivateKey = {gizli}\n"
        f"Address = {ayar.address}\n"
        "\n"
        "[Peer]\n"
        f"PublicKey = {ayar.server_public_key}\n"
        f"Endpoint = {ayar.endpoint}\n"
        f"AllowedIPs = {ayar.allowed_ips}\n"
        f"PersistentKeepalive = {ayar.keepalive}\n"
    )


# ---------------------------------------------------------------------------
# SSH yönetim anahtarı (TOFU: ilk gelen anahtar sabitlenir)
# ---------------------------------------------------------------------------

def ssh_anahtarini_coz(metin: str) -> tuple[str, str] | None:
    """``"ssh-ed25519 AAAA... yorum"`` → (tür, gövde). Tek satır değilse ya da tür
    bilinmiyorsa None. Yorum atılır: satıra her zaman ``alca-vpn`` yazılır."""
    if "\n" in metin or "\r" in metin:
        return None
    parcalar = metin.split()
    if len(parcalar) < 2 or parcalar[0] not in SSH_TURLERI or not SSH_GOVDESI.match(parcalar[1]):
        return None
    return parcalar[0], parcalar[1]


def _satirdaki_anahtar(satir: str) -> tuple[str, str] | None:
    parcalar = satir.split()
    for sira, parca in enumerate(parcalar[:-1]):
        if parca in SSH_TURLERI:
            return parca, parcalar[sira + 1]
    return None


def _isaretli_mi(satir: str) -> bool:
    parcalar = satir.split()
    return len(parcalar) >= 3 and parcalar[-1] == SSH_ISARETI and not satir.lstrip().startswith("#")


def sunucu_kaynagi(allowed_ips: str) -> str:
    """``from=`` deseni: Pi'nin ulaşabildiği tek yer, sunucunun VPN adresi.
    ``10.88.0.1/32`` → ``10.88.0.1``; daha geniş ağ CIDR olarak kalır."""
    desenler = []
    for parca in allowed_ips.split(","):
        ag = ipaddress.ip_network(parca.strip(), strict=False)
        desenler.append(str(ag.network_address) if ag.prefixlen == ag.max_prefixlen else str(ag))
    return ",".join(desenler)


def ssh_satiri(anahtar: tuple[str, str], kaynak: str) -> str:
    return f'from="{kaynak}",{SSH_SECENEKLERI} {anahtar[0]} {anahtar[1]} {SSH_ISARETI}'


def ssh_anahtarini_isle(yollar: Yollar, ayar: VpnAyari, g: Gunluk) -> bool:
    """Sunucunun SSH anahtarını root'un authorized_keys'ine BİR KEZ ekler.

    - ``alca-vpn`` işaretli satır yoksa eklenir; dosyadaki öbür satırlara dokunulmaz.
    - İşaretli satır istenenle aynıysa bir şey yapılmaz.
    - İşaretli satır FARKLIYSA (başka anahtar, başka kaynak adres) DEĞİŞTİRİLMEZ,
      günlüğe uyarı yazılır: CRM ele geçirilse de Pi'ye kendi anahtarını sokamaz.
    - Yerel yönetici ``/etc/alca-pi-agent/vpn-ssh-yenile`` dosyasını koyduysa
      işaretli satırlar istenen satırla bir kez değiştirilir ve dosya silinir.

    False = hata (çıkış 1). Uyarı hata değildir.
    """
    if not ayar.ssh_public_key:
        return True
    anahtar = ssh_anahtarini_coz(ayar.ssh_public_key)
    if anahtar is None:
        g.hata("HATA: sunucunun SSH anahtari gecersiz; authorized_keys degistirilmedi")
        return False
    istenen = ssh_satiri(anahtar, sunucu_kaynagi(ayar.allowed_ips))
    try:
        klasor_hazirla(yollar.ssh_klasoru, 0o700)
        mevcut = _oku(yollar.authorized_keys) or ""
        satirlar = mevcut.splitlines()
        isaretliler = [s for s in satirlar if _isaretli_mi(s)]

        if yollar.ssh_yenile.exists():
            yeni = [s for s in satirlar if not _isaretli_mi(s)] + [istenen]
            atomik_yaz(yollar.authorized_keys, "\n".join(yeni) + "\n", 0o600)
            yollar.ssh_yenile.unlink()
            g.bilgi(f"SSH yonetim anahtari yenilendi ({yollar.ssh_yenile} istegi; dosya silindi)")
            return True

        if not isaretliler:
            onek = mevcut if not mevcut or mevcut.endswith("\n") else mevcut + "\n"
            atomik_yaz(yollar.authorized_keys, onek + istenen + "\n", 0o600)
            g.bilgi(
                f"SSH yonetim anahtari eklendi: {yollar.authorized_keys} "
                f"(yalniz {sunucu_kaynagi(ayar.allowed_ips)} adresinden)"
            )
            return True

        _izni_esitle(yollar.authorized_keys, 0o600)
        if isaretliler == [istenen]:
            return True
        if all(_satirdaki_anahtar(s) == anahtar for s in isaretliler):
            neden = "ayni anahtar ama satir (kaynak adres/secenekler) farkli"
        else:
            neden = "sunucunun SSH anahtari Pi'de sabitlenen anahtardan FARKLI"
        g.uyari(
            f"UYARI: {neden}; {yollar.authorized_keys} DEGISTIRILMEDI (ilk anahtar sabit). Degisiklik "
            f"bilerek yapildiysa Pi'de: sudo mkdir -p {yollar.ssh_yenile.parent} && sudo touch {yollar.ssh_yenile}"
        )
        return True
    except OSError as exc:
        g.hata(f"HATA: SSH anahtari yazilamadi: {exc}")
        return False


# ---------------------------------------------------------------------------
# Akış
# ---------------------------------------------------------------------------

def tuneli_ac(yollar: Yollar, komut: Any, g: Gunluk, gizli: str, acik: str, ayar: VpnAyari, ssh_acik: bool) -> int:
    istenen = conf_metni(gizli, ayar)
    degisti = _oku(yollar.conf) != istenen
    try:
        if degisti:
            atomik_yaz(yollar.conf, istenen, 0o600)
            g.bilgi(f"{yollar.conf} yazildi (adres {ayar.address}, sunucu {ayar.endpoint})")
        else:
            _izni_esitle(yollar.conf, 0o600)
    except OSError as exc:
        g.hata(f"HATA: {yollar.conf} yazilamadi: {exc}")
        return 1

    tamam = True
    if not birim_etkin_mi(komut, WG_BIRIMI):
        tamam &= _uygula(komut, g, ["systemctl", "enable", WG_BIRIMI], f"{WG_BIRIMI} etkinlestirildi (acilista baslar)")
    if birim_aktif_mi(komut, WG_BIRIMI):
        if degisti:
            tamam &= _uygula(komut, g, ["systemctl", "restart", WG_BIRIMI], f"{WG_BIRIMI} yeni ayarla yeniden baslatildi")
    else:
        tamam &= _uygula(komut, g, ["systemctl", "start", WG_BIRIMI], f"{WG_BIRIMI} baslatildi")

    tamam &= ssh_anahtarini_isle(yollar, ayar, g)
    if not ssh_acik:
        tamam &= _uygula(
            komut, g, ["systemctl", "enable", "--now", "ssh"],
            "SSH servisi calismiyordu; etkinlestirildi ve baslatildi (parola ayarina dokunulmadi)",
        )
    g.bilgi(f"VPN durum=active adres={ayar.address} sunucu={ayar.endpoint} acik_anahtar={acik}")
    return 0 if tamam else 1


ACIKLAMALAR = {
    "pending": "CRM'de onay bekliyor: sistem sahibi CRM'den 'Erisimi ac' demeli",
    "disabled": "sistem sahibi erisimi kapatti",
}


def tuneli_kapat(yollar: Yollar, komut: Any, g: Gunluk, durum: str, acik: str) -> int:
    """Tünel durur, devre dışı kalır, conf silinir; anahtar KALIR.

    Sıra önemli: ``wg-quick down`` conf'u okur. Önce durdurulur, sonra silinir;
    durdurulamazsa conf silinmez ki sonraki çalışma yeniden deneyebilsin.
    """
    tamam = True
    if birim_aktif_mi(komut, WG_BIRIMI) or birim_etkin_mi(komut, WG_BIRIMI):
        tamam = _uygula(
            komut, g, ["systemctl", "disable", "--now", WG_BIRIMI], f"{WG_BIRIMI} durduruldu ve devre disi birakildi",
        )
    if tamam and yollar.conf.exists():
        try:
            yollar.conf.unlink()
            g.bilgi(f"{yollar.conf} silindi (anahtar duruyor: {yollar.anahtar})")
        except OSError as exc:
            g.hata(f"HATA: {yollar.conf} silinemedi: {exc}")
            tamam = False
    g.bilgi(f"VPN durum={durum} ({ACIKLAMALAR[durum]}); tunel kapali. acik_anahtar={acik}")
    return 0 if tamam else 1


def _zaman_asimi(ortam: Mapping[str, str], g: Gunluk) -> float:
    anahtar, deger = ajan.ayar_degeri(ortam, "ALCA_HTTP_TIMEOUT")
    if not deger:
        return VARSAYILAN_ZAMAN_ASIMI
    try:
        sayi = float(deger)
    except ValueError:
        sayi = 0.0
    if sayi > 0:
        return sayi
    g.uyari(f"UYARI: {anahtar} gecersiz ({deger!r}); {VARSAYILAN_ZAMAN_ASIMI:g} sn kullaniliyor")
    return VARSAYILAN_ZAMAN_ASIMI


def calistir(
    *,
    ortam: Mapping[str, str] | None = None,
    kok: Path | str = "/",
    komut: Any = None,
    oturum: Any = None,
) -> int:
    """Bir yoklama. Çıkış kodu modül belgesinde ("ÇIKIŞ KODU")."""
    ortam = os.environ if ortam is None else ortam
    yollar = Yollar(Path(kok))
    komut = SistemKomutu() if komut is None else komut
    g = Gunluk()
    crm_url = ajan.ayar_degeri(ortam, "ALCA_CRM_URL")[1]
    token = ajan.ayar_degeri(ortam, "ALCA_DEVICE_TOKEN")[1]
    g.gizle(token)

    if not komut.var_mi("wg"):
        g.uyari(
            "UYARI: wg komutu yok (wireguard-tools kurulu degil); uzaktan erisim atlandi. "
            "Kurmak icin: cd ~/alca-pi-agent && bash update.sh"
        )
        return 0
    if not crm_url or not token or token == "PASTE_DEVICE_TOKEN_HERE":
        g.bilgi(f"NOT: {ajan.ENV_DOSYASI} icinde ALCA_CRM_URL ya da ALCA_DEVICE_TOKEN yok; uzaktan erisim atlandi.")
        return 0
    zaman_asimi = _zaman_asimi(ortam, g)

    try:
        gizli = anahtari_hazirla(yollar, komut, g)
        g.gizle(gizli)
        acik = acik_anahtar(komut, gizli)
    except (VpnHatasi, OSError) as exc:
        ek = " (root gerekli: sudo ile calistirin)" if isinstance(exc, PermissionError) else ""
        g.hata(f"HATA: {exc}{ek}")
        return 1

    ssh_acik = birim_aktif_mi(komut, *SSH_BIRIMLERI)
    istek = {
        "token": token,
        "public_key": acik,
        "hostname": socket.gethostname(),
        "agent_version": ajan.AGENT_VERSION,
        "ssh_active": ssh_acik,
    }
    if oturum is None:
        oturum = requests.Session()
    try:
        govde = sunucuya_sor(oturum, crm_url.rstrip("/") + UC_NOKTA, istek, zaman_asimi)
    except VpnHatasi as exc:
        g.hata(f"HATA: {exc}; hicbir sey degistirilmedi")
        return 1
    if govde is None:
        return 0  # 404: sunucuda VPN kurulu değil. Sözleşme gereği sessiz.

    durum = govde.get("state")
    if durum not in DURUMLAR:
        g.hata(f"HATA: sunucu bilinmeyen durum dondu ({str(durum)[:40]!r}); hicbir sey degistirilmedi")
        return 1
    if durum != "active":
        return tuneli_kapat(yollar, komut, g, durum, acik)
    try:
        ayar = ayari_oku(govde)
    except VpnHatasi as exc:
        g.hata(f"HATA: {exc}; hicbir sey degistirilmedi")
        return 1
    return tuneli_ac(yollar, komut, g, gizli, acik, ayar, ssh_acik)


def main() -> int:
    # Kök BİLEREK ortamdan okunmaz (install.sh'deki ALCA_KOK gibi değil): komutlar
    # gerçek systemd'ye gider, başka kökteki conf'u wg-quick okumaz. Testler kökü
    # ve çalıştırıcıyı calistir()'a parametre olarak verir.
    return calistir()


if __name__ == "__main__":
    raise SystemExit(main())
