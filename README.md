# AL-CA ERP Raspberry Pi Makine Ajanı

> **Sahaya kurulum GitHub'daki `Enes3078/alca-pi-agent` reposundan yapılır**
> (`bootstrap.sh` / `update.sh`). Bu dizindeki kod, test ve kurulum betikleri
> o repoyla **birebir aynı** tutulur; değişiklik önce burada yapılıp testleri
> geçince oraya gönderilir. Aşağısı CRM tarafının anlamını anlatır; kurulum
> adımları için GitHub reposunun README'sine bakın.
>
> 2026-09 dersi: bu iki kopya bir kez ayrıştı ve 6 Ağustos'taki gönderim
> düzeltmesi GitHub'a hiç gitmedi — `update.sh` çalıştıran Pi eski sürüme
> dönüyordu. Eşitlik denetimi:
> `diff <(git show HEAD:deploy/raspberry-pi/alca_pi_agent.py) <(curl -s https://raw.githubusercontent.com/Enes3078/alca-pi-agent/main/alca_pi_agent.py)`


Bu ajan, makineden Raspberry Pi'a gelen 3.3V sinyali okuyup AL-CA ERP üretim API'sine gönderir. İki çalışma tipi vardır:

- `pulse`: GPIO17'deki her tam sinyal çevrimini (boş → 3.3V → boş) 1 işlem olarak sayar.
- `duration`: GPIO17 yüksek kaldığı süreyi ölçer ve süreyi üretim verisi olarak gönderir.

Her iki modda da günlük sayaç gece yeni güne geçince sıfırlanır, fakat olay geçmişi yerel SQLite logunda saklanır. İnternet veya CRM kesilirse veriler kuyruğa alınır ve tekrar gönderilir.

Bir Pi bir makinede birden fazla portu (pini) da okuyabilir; her port kendi modunda
sayılır, CRM onları formülle birleştirir. Portlar Pi'de değil CRM'de tanımlanır:
"Çok girişli (çok portlu) cihaz". CRM'de port tanımlı değilse ajan yukarıdaki gibi tek
pinle çalışır.

## Fiziksel Bağlantı

Bağlamadan önce aşağıdaki **Kablolama kontrol listesi**ni okuyun. Varsayılan bağlantı:

- Raspberry Pi fiziksel pin 11: sinyal girişi, BCM/GPIO17.
- Raspberry Pi fiziksel pin 9: GND / Terra.
- Makineden gelen sinyal GPIO'ya 3.3V logic olarak gelmelidir.
- Kurulum sihirbazının önerdiği bağlantı: fiziksel pin 13, BCM/GPIO27. Bu durumda `ALCA_GPIO_BCM=27` yazılır.

```text
Makine 3.3V pulse/sinyal çıkışı -> Raspberry Pi fiziksel pin 11 (GPIO17)
Makine GND / Terra              -> Raspberry Pi fiziksel pin 9 (GND)
```

GPIO27 kullanılan bağlantı:

```text
Makine 3.3V pulse/sinyal çıkışı -> Raspberry Pi fiziksel pin 13 (GPIO27)
Makine GND / Terra              -> Raspberry Pi fiziksel pin 9 (GND)
```

Önemli:

- GPIO pinine 5V, 12V, 24V veya endüstriyel makine voltajı doğrudan bağlanmaz.
- Makineden gelen sinyal 3.3V değilse optokuplör, röle modülü veya seviye dönüştürücü kullan.
- Optokuplör yoksa makine GND/Terra hattı ile Raspberry Pi GND ortak referans olmalıdır. Optokuplör varsa ortak GND gerekmez (yalıtımın amacı budur).

## Kablolama kontrol listesi

Elektrikçi için. Sayım yanlışsa ya da makine dururken vuruş geliyorsa önce bu liste
baştan sona kontrol edilir. Sahte vuruşların çoğu yazılımdan değil kablodan gelir.

1. **Sinyal doğru yerden mi alınıyor?** Sinyal, makinenin "bir iş bitti" anlamına
   gelen çıkışından alınmalı: çevrim sonu çıkışı, parça sayım çıkışı ya da hareketin
   sonunu gören bir sensör. İkaz lambası, flaşör, pompa rölesi ya da "makine açık"
   lambası hattı OLMAZ; bunlar iş yapılmadan da yanıp söner.
2. **Gerilim.** Makine sinyali 24 V (ya da 12 V, 5 V) ise araya o gerilime uygun
   optokuplör (yalıtım) kartı konur. Pi'nin pinine 3,3 V'tan yüksek gerilim ASLA
   doğrudan bağlanmaz.
3. **Gerilimsiz röle kontağı kullanılıyorsa** (Pi'nin kendi iç direnci çok zayıftır,
   tek başına yetmez):
   - Kontak 3,3 V pini ile giriş pini arasındaysa: giriş ile GND arasına 10 kΩ direnç
     ve 100 nF kondansatör takılır. Ayar: `ALCA_PULL_UP=false`, `ALCA_PULSE_EDGE=rising`.
   - Kontak giriş pini ile GND arasındaysa: giriş ile 3,3 V arasına 4,7–10 kΩ direnç
     takılır. Pull-up açıkken ajan seviyeyi **ters** okur: kontak kapalı (pin GND'de)
     = 1, açık = 0 ("Pull-up ve okunan seviye"). NO (normalde açık, işte kapanan)
     kontakta ayar: `ALCA_PULL_UP=true`, `ALCA_PULSE_EDGE=rising` (süre modunda
     `ALCA_DURATION_ACTIVE_LEVEL=high`). NC (normalde kapalı, işte açılan) kontakta:
     `ALCA_PULL_UP=true`, `ALCA_PULSE_EDGE=falling` (süre modunda `low`).
     26.11.2026'ya kadar bu satır kontak tipini ayırmadan `falling` diyordu; NO kontakla
     o ayarla kurulmuş Pi `rising`'e çevrilir (aşağıda "Belge eskiden falling diyordu").
4. **Makine kapalıyken giriş boşta kalmamalı.** Deneme: servis durdurulur
   (`sudo systemctl stop alca-pi-agent`), makine kapatılır,
   `sudo python3 /opt/alca-pi-agent/diagnose_gpio.py --is-sayisi 0` 10 dakika
   çalıştırılır. Ekranda tek bir `SAYILDI` satırı bile görünmemeli. Görünüyorsa giriş
   boşta kalıyor (yüzüyor) ya da parazit alıyor: 3. ve 5. maddelere dönülür. Bu deneme
   gerçek iş ölçümüyle aynı koşuda yapılmaz ("Ayarı ölçerek bulmak").
5. **Kablo.** Blendajlı (ekranlı) ve olabildiğince kısa olmalı. Blendaj yalnız Pi
   tarafında GND'ye bağlanır. Motor, kaynak ve kontaktör kablolarıyla aynı kanaldan
   geçmez; kesişmesi gerekiyorsa dik açıyla kesişir.
6. **Bobinler.** Kontaktör ve valf bobinlerinde söndürücü (RC ya da diyot) takılı olmalı.
7. **GND.** Optokuplör varsa ortak GND gerekmez. Yoksa GND tek bir noktadan bağlanır.
8. **Pi'nin saati doğru olmalı.** `timedatectl` komutu
   `System clock synchronized: yes` göstermeli. Pi'de pilli saat yoktur, saati
   internetten alır (ayrıntı: "Saat" bölümü).
9. **Tek ajan çalışmalı.** `pgrep -af alca_pi_agent` tek satır vermeli; eski
   kurulumdan kalma ikinci bir servis ya da elle başlatılmış kopya olmamalı. Yeni
   sürüm ikinci kopyayı zaten başlatmaz; `update.sh` de fazla kopya görürse uyarır.
10. **Ajan sürümü güncel olmalı.** `bash update.sh` çalıştırılır ve bu dosyanın
    başındaki eşitlik denetimi yapılır. `update.sh` kurulu sürümü yazar; sürüm ajanın
    açılış satırında (`journalctl -u alca-pi-agent`) ve CRM'e giden her kayıtta
    (ölçen: `measured_by_version`, gönderen: `agent_version`) da görünür.

## Pull-up ve okunan seviye

Ajan ve `diagnose_gpio.py` pinin **fiziksel** seviyesini değil gpiozero'nun verdiği
değeri (`value`) okur. gpiozero `DigitalInputDevice(pin, pull_up=True)` bu değeri
kendiliğinden **ters** verir: pin GND'deyken (kontak kapalı) `value` 1, boştayken
(iç direnç pini 3,3 V'a çeker) 0. `ALCA_PULSE_EDGE` ve `ALCA_DURATION_ACTIVE_LEVEL`
(CRM girişinde `pulse_edge`, `duration_active_level`) bu **okunan** değere göredir.

| Bağlantı | `ALCA_PULL_UP` | Boşta okunan | İşte okunan | Vuruş kenarı | Süre seviyesi |
| --- | --- | --- | --- | --- | --- |
| 3,3 V sinyal (optokuplör, seviye dönüştürücü) ya da kontak 3,3 V ile pin arasında, pin–GND arasında 10 kΩ | `false` | 0 | 1 | `rising` | `high` |
| NO kontak (normalde açık, işte kapanır) pin ile GND arasında (iç pull-up, istenirse ek 4,7–10 kΩ pin–3,3 V) | `true` | 0 | 1 | `rising` | `high` |
| NC kontak (normalde kapalı, işte açılır) pin ile GND arasında, pull-up açık | `true` | 1 | 0 | `falling` | `low` |
| Kontak pin ile GND arasında, pin–3,3 V dış direnç var, iç pull-up KAPALI | `false` | 1 | 0 | `falling` | `low` |

Kural kısaca: makine boşta dururken `diagnose_gpio.py` açılışta `initial=0` gösteriyorsa
`rising` / `high`, `initial=1` gösteriyorsa `falling` / `low`. Pull-up açıkken bu,
NO kontakta `rising` / `high`, NC kontakta `falling` / `low` demektir.

NO kontakta yanlış birleşimin belirtisi (`pull_up=true` + `falling`): ajan işler
ARASINDAKİ boşluğu "aktif" sayar. Boşluk `ALCA_PULSE_MAX_ACTIVE_SECONDS`'tan (öndeğer
10 sn) uzunsa vuruş günlükte `pulse ignored reason=active_too_long` ile düşer; kısa
boşluklu makinede sayım tutar gibi görünür ama vuruş işin değil boşluğun sonunda
sayılır. Süre modunda NO kontak + `pull_up=true` + `low` makinenin DURDUĞU süreyi
çalışma sayar. Kontak tipini yazılım bilemez; bu yüzden uyarılar yalnız kanıtla çıkar:
ajan, pin açılışta aktif (0) okunuyorsa ve ilk `active_too_long` düşüşünde günlüğe
`UYARI: pull_up=true ile pulse_edge=falling ...` yazar; `diagnose_gpio.py` açılışta
pin aktif okunuyorsa, özette de vuruş "aktif çok uzun" diye düştüyse yazar. Boşta 1
okunan NC kurulum uyarı görmez. Kurulum sihirbazı mevcut ayarı korur, yalnız NO/NC
farkını yazar.

NC kontak çok kısa açılıyorsa (ör. röle tam çekmediği için birkaç ms) vuruş
`ALCA_PULSE_MIN_ACTIVE_SECONDS`'tan kısa kalıp sayılmaz: `diagnose_gpio.py` ile açılma
süresi ölçülür, `pulse_min_active_seconds` ve `poll_interval_seconds` buna göre
küçültülür. Önce kablo ve röle beslemesi düzeltilir; kısa süre ancak bundan sonra
ayarla karşılanır.

**Ajan neden düzeltilmedi:** okumayı fiziksel seviyeye çevirmek, sahada `pull_up=true`
ile çalışan her kurulumun anlamını bir güncellemeyle sessizce tersine çevirirdi (doğru
ayarlı `rising` kurulumlar boşluğu saymaya başlardı). Bu yüzden ajan davranışı
korundu; belge, sihirbaz, teşhis aracı ve CRM ipuçları düzeltildi.

**Belge eskiden falling diyordu.** 26.11.2026'ya kadar "Kablolama kontrol listesi" 3.
madde, kontak pin ile GND arasındayken kontak tipini ayırmadan `ALCA_PULL_UP=true`,
`ALCA_PULSE_EDGE=falling` diyordu; bu NO kontakta ters. O ayarla kurulmuş Pi'de:
`sudo systemctl stop alca-pi-agent`, makine boştayken
`sudo python3 /opt/alca-pi-agent/diagnose_gpio.py --is-sayisi 0` çalıştırılır.
`initial=0` ve uyarı satırı görünüyorsa kontak NO'dur: ayar `bash install.sh
--configure` ile `rising` yapılır, çok girişli cihazda CRM'de girişin `pulse_edge`
ayarı `rising` yapılır. `initial=1` görünüyorsa kontak NC'dir ve `falling` doğrudur.
Sahadaki ilk örnek 26.11.2026 Vakum-1 (giriş `a`, BCM22, kuru röle kontağı GPIO22–GND):
önce NO kontakla `rising` yapıldı, röle tam çekmediği için NC kontağa geçildi ve
`falling` ile sayıyor.

## CRM Tarafı

1. `İmalat Yönetimi > Cihaz & Veri` ekranında ilgili istasyona bir cihaz oluştur.
2. Cihaz tokenını kopyala.
3. Tablet ekranında seçili olan iş emri CRM tarafından istasyonun aktif RPi hedefi olarak kaydedilir. Aynı istasyonda çok sayıda açık iş emri olsa bile Pi sayımı tablette seçili işe yazılır.
4. `ALCA_LINE_ID` yalnız cihazın kalıcı olarak tek bir iş emri satırına sabitlenmesi gereken özel kurulumlarda kullanılır. Normal tablet kullanımında boş bırakılır.
5. Pi makinenin birden fazla portunu okuyacaksa portlar cihazın **Girişler** bölümünde tanımlanır ("Çok girişli (çok portlu) cihaz"). Tek portlu cihazda Girişler boş kalır.

Önerilen cihaz eşlemeleri:

| Kaynak path | Hedef alan | Tip | Zorunlu |
| --- | --- | --- | --- |
| `$.counter.delta` | `quantity_delta` | number | hayır |
| `$.counter.total` | `counter_value` | number | hayır |
| `$.line_id` | `line_id` | number | hayır |
| `$.operator_id` | `operator_id` | text | hayır |

Ajan zaten `quantity_delta`, `counter_value`, `idempotency_key`, `gpio`, `timestamp`, `counter` alanlarını gönderir. Tam liste: "Ajanın gönderdiği alanlar".

## Raspberry Pi Kurulum

Raspberry Pi OS üzerinde:

```bash
sudo apt update
sudo apt install -y python3-gpiozero python3-requests python3-rpi.gpio sqlite3

sudo mkdir -p /opt/alca-pi-agent /var/lib/alca-pi-agent
sudo cp alca_pi_agent.py /opt/alca-pi-agent/alca_pi_agent.py
sudo cp diagnose_gpio.py /opt/alca-pi-agent/diagnose_gpio.py
sudo cp alca-pi-agent.service /etc/systemd/system/alca-pi-agent.service
sudo cp alca-pi-agent.env.example /etc/alca-pi-agent.env
sudo nano /etc/alca-pi-agent.env
```

`/etc/alca-pi-agent.env` içinde en az şu alanları doldur:

```env
ALCA_CRM_URL=https://crm.firmaniz.com
ALCA_DEVICE_TOKEN=CRMDEKI_CIHAZ_TOKENI
ALCA_GPIO_BCM=27
```

`ALCA_STATION_CODE` **boş bırakılır**: boşken kayıtlar cihazın CRM'deki kendi istasyonuna
yazılır. Yalnız veri başka bir istasyona yazılacaksa CRM'deki **tam** istasyon kodu yazılır
(makine adı değil). CRM'de olmayan kodu sunucu `unknown_station` hatasıyla reddeder; ajan
açılışta kod cihazın istasyonundan farklıysa `UYARI: ALCA_STATION_CODE=...` yazar. Kuyrukta
bekleyen kayıt gönderilirken bu satırın o anki değeri kullanılır: kod düzeltilip servis yeniden
başlatılınca reddedilmiş kayıtlar kendiliğinden gider (2026-12-01).

Servisi başlat:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now alca-pi-agent
sudo systemctl status alca-pi-agent
journalctl -u alca-pi-agent -f
```

## Sahadaki Pi nasıl geçer

Ürünün eski adıyla (`udar-pi-agent`) kurulu Pi'de yapılacak tek şey her zamanki
güncellemedir:

```bash
cd ~/udar-pi-agent && bash update.sh
```

Güncelleme, `install.sh` içindeki tek seferlik geçişi çalıştırır. Bir kez geçen Pi'de
bir daha çalışmaz; yarım kalırsa aynı komutla kaldığı yerden sürer. Güncellenmemiş
Pi'de hiçbir şey değişmez, eski ajan saymaya devam eder: CRM iki ajanı birlikte kabul
eder (gövdedeki alanlar aynıdır).

| Ne | Ne olur |
| --- | --- |
| Eski servis | Durdurulur ve devre dışı kalır. Durmazsa geçiş yapılmaz, hiçbir dosya taşınmaz (iki ajan aynı makineyi iki kez sayar). |
| Ayarlar | `/etc/udar-pi-agent.env` → `/etc/alca-pi-agent.env` (izin 600). Yalnız `UDAR_` öneki `ALCA_` olur; token dahil değerler aynen kalır. Yeni dosya zaten varsa üzerine yazılmaz. |
| Kuyruk | `/var/lib/udar-pi-agent` bütün olarak `/var/lib/alca-pi-agent` olur; gönderilmemiş kayıtlar yeni ajanla gider. `ALCA_QUEUE_DB` eski klasörü gösteriyorsa yeni klasöre çevrilir, başka yola dokunulmaz. Kuyruk eski uygulama klasöründeyse (`/opt/udar-pi-agent`) o klasör silinmez, uyarılır. |
| Yeni servis | Başlatılır, ayakta kaldığı doğrulanır. Kalmazsa nedeni görme ve düzeltme komutları yazılır; kuyruk ve ayarlar durur. Sonra `bash update.sh` işi tamamlar. |
| Eski ad | Eski `update.sh`'nin son adımları (`systemctl restart/status`) çalışsın diye yalnız bu Pi'de takma ad (symlink) kalır; bir sonraki `update.sh` onu kaldırır. |
| Klasör | `~/udar-pi-agent` → `~/alca-pi-agent`, `origin` yeni adres. Bundan sonra `cd ~/alca-pi-agent && bash update.sh`. Hedef klasör varsa taşınmaz, uyarılır; güncelleme yine de başarılıdır. |

Kuyruk klasörünün hedefi doluysa (`/var/lib/alca-pi-agent` içinde dosya varsa) iki
kuyruk birleştirilmez: eski klasör yerinde kalır, `ALCA_QUEUE_DB` onu gösterir ve her
güncellemede uyarı çıkar. Kayıt kaybolmaz. Hedef boşaltılırsa sonraki güncelleme taşır.

Eski env dosyası token içerdiği için `/etc/alca-pi-agent.env.gecis-yedegi` adıyla 600
izinle durur; geçiş sorunsuzsa silinebilir. Yeni ajan elle kopyalansa da eski ayarla
çalışır: her ayarı önce `ALCA_X`, yoksa ya da boşsa `UDAR_X` anahtarından okur; kuyruk
yolu verilmemişse yeni dosya yokken eski kuyruğu kullanır.

Geçişin gerçek eski `update.sh` ile sınaması: `python3 test_pi_gecis.py` (sahte
`sudo`/`systemctl` ve geçici kökle çalışır; ana depo geçmişi yoksa atlanır).

Eski Pi'ler kodu eski depo adresinden çeker; bu yüzden GitHub'daki depo **yeniden
adlandırılır, yeni depo açılmaz**. GitHub eski adresi yeni adrese yönlendirir.

Yeni adrese erişilemezse geçen Pi kırılmaz: `origin` değişmez, uyarı yazılır, sonraki
güncelleme eski adresten sürer.

## Uzaktan erişim (VPN)

Ana sunucudan her Pi'ye bağlanmak (SSH) ve onu güncellemek için WireGuard tüneli.
Erişimi CRM'de yalnız sistem sahibi açar ve kapatır; üçüncü taraf hizmet yoktur.

**Ne yapar.** `alca-vpn.timer`, `alca_vpn.py`'yi açılıştan 30 sn sonra, sonra 5
dakikada bir root olarak çalıştırır (`alca-vpn.service`, oneshot). Ayarları ajanın env
dosyasından okur (`ALCA_CRM_URL`, `ALCA_DEVICE_TOKEN`; eski `UDAR_` adları da geçer).
Her çalışmada Pi'nin WireGuard anahtarı yoksa üretilir (`/etc/wireguard/alca.key`,
600) ve CRM'e (`POST /api/production/pi/vpn/`) cihaz tokenı, açık anahtar, makine adı,
ajan sürümü ve SSH'nin çalışıp çalışmadığı bildirilir. CRM'in cevabına göre:

| CRM durumu | Pi'de ne olur |
| --- | --- |
| `pending` (yeni Pi ya da anahtarı değişmiş Pi) | Tünel kapalı kalır; sistem sahibi CRM'den "Erişimi aç" diyene kadar beklenir. |
| `active` | `/etc/wireguard/alca.conf` (600) yazılır — içerik değişmediyse dosyaya dokunulmaz, tünel yeniden başlamaz — ve `wg-quick@alca` etkin ve çalışır tutulur. SSH yönetim anahtarı eklenir (aşağıda); SSH servisi çalışmıyorsa etkinleştirilip başlatılır. |
| `disabled` | Tünel durur ve devre dışı kalır, conf silinir. Anahtar kalır: erişim yeniden açılınca kimlik aynıdır. |
| 404 | Sunucuda VPN kurulu değil: hiçbir şey yapılmaz, günlüğe de yazılmaz. |

Ağ ya da CRM hatasında hiçbir şey değişmez, açık tünel açık kalır; birim o çalışmada
"failed" görünür, zamanlayıcı 5 dk sonra yine dener. `wg` yoksa (`wireguard-tools`
kurulamadıysa) tek satır uyarı yazılır. Ajan bunların hiçbirinden etkilenmez.

**Güvenlik.**

- Pi yalnız sunucuya ulaşır: Pi'nin `AllowedIPs`'i yalnız sunucunun VPN adresidir. Pi
  başka Pi'ye ulaşamaz, Pi'nin internet trafiği tünelden geçmez.
- Gizli anahtar Pi'de kalır; CRM'e yalnız açık anahtar gider. Cihaz tokenı ve gizli
  anahtar hiçbir günlüğe yazılmaz. Anahtar dosyası bozuksa yeniden üretilmez (Pi'nin
  kimliği sessizce değişmesin); hata yazılır.
- SSH yönetim anahtarı ilk seferde sabitlenir: root'un `authorized_keys`'ine bir kez
  `from="<sunucunun VPN adresi>",no-agent-forwarding,no-X11-forwarding,no-port-forwarding <anahtar> alca-vpn`
  satırı eklenir (yalnız tünelden, yönlendirmesiz). Dosyadaki öbür satırlara dokunulmaz.
  CRM sonradan başka bir anahtar gönderirse satır DEĞİŞTİRİLMEZ, günlüğe uyarı yazılır:
  CRM ele geçirilse bile Pi'ye kendi anahtarını sokamaz.
- Yerel yenileme dosyası: sunucunun anahtarı bilerek değiştiyse (sunucu yeniden kuruldu)
  Pi'nin başındaki yönetici bir kez
  `sudo mkdir -p /etc/alca-pi-agent && sudo touch /etc/alca-pi-agent/vpn-ssh-yenile`
  der. Sonraki çalışma satırı yeni anahtarla yeniler ve dosyayı siler.
- SSH servisi kapalıysa açılır, parola ayarına dokunulmaz. SSH yerel ağdan da dinler;
  parolayla girişin açık kalıp kalmayacağı Pi'nin kendi ayarıdır.

**Sahada tek seferlik.** Her Pi'de bir kez:

```bash
cd ~/alca-pi-agent && bash update.sh
```

Güncelleme `wireguard-tools`'u kurar, yardımcıyı ve iki birimi yerleştirir, zamanlayıcıyı
açar ve yardımcıyı hemen bir kez çalıştırır. Çıktının sonunda
`Uzaktan erisim (VPN): zamanlayici calisiyor, tunel ...` satırı görünür; ilk seferde
tünelin kapalı olması normaldir. Pi CRM'de onay bekleyen olarak belirir; sistem sahibi
"Erişimi aç" deyince en geç 5 dk içinde tünel açılır. `wireguard-tools` kurulamazsa
(eski paket listesi, internet yok) güncelleme yine biter, uyarı yazılır; sonraki
`update.sh` yeniden dener.

**Durum.**

```bash
systemctl status alca-vpn.timer            # zamanlayıcı ve sonraki çalışma zamanı
sudo wg show alca                          # tünel: son el sıkışma, aktarılan veri
journalctl -u alca-vpn -n 50 --no-pager    # her çalışmanın satırları (durum, hata, uyarı)
sudo systemctl start alca-vpn              # beklemeden bir kez çalıştır
```

Yönetim sunucunun kendisinden yapılır: önce sunucuya, oradan
`ssh -i /root/.ssh/alca_pi root@<Pi'nin VPN adresi>` (adres CRM'de görünür).

Sınama: `python3 -m unittest test_alca_vpn` (ağa ve gerçek systemctl'e çıkmaz);
kurulum adımları `test_pi_gecis.py`'de.

## Pulse Modu

Her tam sinyal çevrimine 1 işlem yazılacak makinelerde. Öndeğerler:

```env
ALCA_MEASUREMENT_MODE=pulse
ALCA_PULSE_EDGE=rising
ALCA_PULSE_MIN_ACTIVE_SECONDS=0.02
ALCA_PULSE_REARM_SECONDS=0.20
ALCA_PULSE_MAX_ACTIVE_SECONDS=10.0
ALCA_PULSE_MIN_INTERVAL_SECONDS=0.20
ALCA_DAILY_RESET=true
```

Ajan kabul ettiği her çevrimde `quantity_delta=1` gönderir; `counter_value` o günün
toplam sayısıdır. Bir vuruş ancak şu sırayla sayılır:

1. pin en az `ALCA_PULSE_REARM_SECONDS` boyunca kararlı biçimde boş kalır,
2. en az `ALCA_PULSE_MIN_ACTIVE_SECONDS` boyunca kararlı biçimde aktif olur,
3. yine en az `ALCA_PULSE_REARM_SECONDS` boyunca boş kalır.

Aktiflik `ALCA_PULSE_MAX_ACTIVE_SECONDS`'tan uzun sürerse (takılı sinyal) sayılmaz.
Önceki vuruştan `ALCA_PULSE_MIN_INTERVAL_SECONDS`'tan daha kısa süre sonra biten
çevrim de sayılmaz. Açılışta aktif kalan pin ve kısa elektrik gürültüsü sayılmaz.
Öndeğerlerle kabul edilen en kısa çevrim yaklaşık 0,22 saniyedir; bu yüzden
öndeğerdeki `ALCA_PULSE_MIN_INTERVAL_SECONDS=0.20` fiilen ek bir koruma getirmez.
Asıl koruma, ayarların makineye göre **ölçülerek** seçilmesidir (aşağıda).

Öndeğerler bilerek tarafsızdır ve değiştirilmez: değişirlerse sahadaki her kurulumun
sayımı değişir.

`ALCA_PULSE_EDGE` (ajanın **okuduğu** değere göre; pull-up açıkken ters, "Pull-up ve
okunan seviye"):

- `rising`: boşta 0, vuruşta 1 okunur (en yaygın; pull-up açık + kontak pin ile GND
  arasında da budur).
- `falling`: boşta 1, vuruşta 0 okunur (pull-up kapalı + pini 3,3 V'a çeken dış direnç).
- `both`: eski bir ayardır ve `rising` ile **aynı** çalışır: tam çevrimi 1 adet sayar,
  her 0/1 değişimini ayrı saymaz. Belge bir dönem aksini söylüyordu, ama kod hiçbir
  zaman öyle saymadı. Kodu belgeye uydurmak, `both` ayarlı cihazların bir güncellemeyle
  sessizce çift saymaya başlaması demekti (bir çevrimde iki değişim var). Bu yüzden
  davranış korundu, belge düzeltildi. Sihirbaz artık `both` önermiyor; ajan eski ayarı
  kabul eder ve açılışta hatırlatır.

`ALCA_BOUNCE_SECONDS` artık okunmuyor. Temmuz 2026'dan (`391b844`) beri kullanılmıyor;
daha eski ajanda gpiozero `Button`'ın `bounce_time` değeriydi. `391b844` sayımı
yukarıdaki çevrim süzgecine taşıdı; o günden beri değer yalnız okunuyordu, pine
verilmiyordu, ama bozuk bir değer ajanı açılışta çökertebiliyordu. Eski ayar
dosyasında kalmışsa zararı yok, silinebilir; ajan açılışta hatırlatır. Süzgeç
yukarıdaki `ALCA_PULSE_*` ayarlarıdır. Sahada Temmuz 2026 öncesi bir ajan hâlâ
çalışıyorsa bu değer onun için geçerlidir; o ajanın vuruş kayıtlarında
(`counter.mode` = `pulse`) `pulse` alanı yoktur. Süre kayıtlarında `pulse` alanı hiçbir
sürümde yoktur; orada bu alanın yokluğu eski ajan demek değildir ("Kaydı hangi ajan
ölçtü?").

## Ayarı ölçerek bulmak (makine türüne göre değil)

Aynı türden iki makine bile farklı sinyal verebilir. Ayar, makinenin adına ya da
türüne göre değil, o makinenin gerçekte ürettiği sinyal ölçülerek seçilir.
`diagnose_gpio.py` ajanın süzgecini aynen kullanır (tek kaynak) ve CRM'e hiçbir şey
göndermez.

1. Servisi durdurun: `sudo systemctl stop alca-pi-agent`
2. **Makine kapalı denemesi (ayrı koşu).** Makine kapalıyken
   `sudo python3 /opt/alca-pi-agent/diagnose_gpio.py --is-sayisi 0` çalıştırıp birkaç
   dakika (kontrol listesi 4. madde: 10 dakika) bekleyin, Ctrl+C ile çıkın. Ekrana hiç
   `SAYILDI` satırı düşmemeli; özet "Ajan MEVCUT ayarla DOGRU sayiyor (0)" demeli ve
   ölçülen çevrim 0 olmalı. Değilse sorun ayarda değil kablodadır (kontrol listesi
   3-6. maddeler): ayar önerisine geçmeyin. Bu denemede ayar önerilmez.
3. **Gerçek iş ölçümü (yeni koşu).** Ölçümü yeniden başlatın:
   `sudo python3 /opt/alca-pi-agent/diagnose_gpio.py`
   (`sudo`, ayar dosyasını okuyabilsin diye; pin, pull-up, kenar ve süzgeç ayarları
   oradan alınır. Denemek için `--pin`, `--pull-up`/`--no-pull-up`, `--edge`,
   `--min-active`, `--rearm`, `--max-active`, `--min-interval` verilebilir.)
   Makine kapalı bekleme bu koşuya karışmasın; makineyi hemen en hızlı GERÇEK
   çalışma temposunda 20-30 iş yapacak şekilde çalıştırın (boşa değil, gerçek işle)
   ve **işleri sayın**. Ekranda her ham değişim, aktif süre ve ajanın o çevrimi sayıp
   saymayacağı (`AJAN SAYARDI` / `ajan saymazdı`) görünür.
4. Ctrl+C ile çıkın. Araç "makine kaç iş yaptı?" diye sorar; saydığınız sayıyı yazın
   (ya da baştan `--is-sayisi 25` verin). Ajanın doğru sayıp saymadığını ancak bu
   sayı söyler: araç, ajanın sayısı ölçümden farklı diye ajanı "hatalı" ilan etmez;
   aynı diye de "doğru" ilan etmez (ajan ile ölçüm aynı işleri birlikte kaçırabilir).
   Sayıyı girmezseniz özet "Kontrol icin is sayisini girin" der ve ayarları `#` ile
   kapalı verir.
5. Özette şunlar yazar: ölçülen gerçek çevrim; ayıklanan kısa kopma ve parazit
   (sayısı ve en uzunu); ajanın **mevcut** ve **önerilen** ayarla aynı kayıtta kaç
   sayacağı; aktif süre, bekleme ve iki çevrim arası (alt %10 ve ortanca); sonuç ve
   **önerilen ayarlar**.
6. Öneriler yalnız özet "AYNEN yapistirilabilir" diyorsa girilir; bunu yalnız gerçek iş
   sayısı girilmiş bir ölçümde der. Giriş: `bash install.sh --configure` ile (ya da
   `sudo nano /etc/alca-pi-agent.env`).
   Sihirbaz "en kısa gerçek çevrim" sorusunda özetteki değeri ister ve iki vuruş arası
   süreyi buna göre önerir. Özet "DOGRUDAN GIRMEYIN" diyorsa satırlar `#` ile kapalı
   gelir ve nedeni yazar (aşağıda).
7. Yeni ayarla ölçümü tekrarlayın: "Ajan MEVCUT ayarla sayardı" sayısı gerçekte
   yapılan iş sayısına eşit olmalı. Sonra servisi başlatın:
   `sudo systemctl start alca-pi-agent`.

Öneri tek bir ölçüme değil sağlam istatistiğe dayanır:

- Kopma ve parazit, değerlerin **dağılımına** bakılarak ayıklanır; tek bir değere
  bakılmaz. Ölçülen değerler kısa ve gerçek diye iki kümeye ayrılır. Ayrım ancak gerçek
  küme en az **5** değerse ve kısa kümenin en uzunu gerçek kümenin alt %10'undan en az
  **4 kat** kısaysa yapılır. Böylece tek bir duraklama ya da tek bir uzun basış bütün
  işleri "kopma" ya da "parazit" yapamaz.
- **Kısa kopma ayıklanır.** Çevrimin ortasında sinyal bir an kopuyorsa (röle ya da
  limit şalteri sıçraması, kontak çırpması) parçalar tek çevrim sayılır. Kopma sayılan
  boşluk: 0,5 sn'den kısa, kısa kümede ve çevrimin en uzun kesintisiz parçasından en az
  4 kat kısa (kopma, kestiği sinyalden kısadır). Hızlı makinede işler arası boşluk
  sinyalden uzundur; duraklamalar olsa da işler birleşmez. Öndeğerli ajan 0,2 sn'den
  kısa kopmayı zaten yutar; öneri bunu bozmaz (bekleme ayarı hiçbir zaman en uzun
  kopmanın altına önerilmez).
- **Kısa parazit ayıklanır.** Aktif süresi 0,1 sn'den kısa, kısa kümede ve sayısı
  gerçek çevrimlerden **az** olan sinyal çevrim sayılmaz. Kısa darbeli sensörde birkaç
  uzun basış gerçek darbeleri parazit yapamaz. Parazit işten kalabalıksa hat bozuktur:
  ayıklanmaz, ölçüm gerçek iş sayısını tutmaz ve özet kabloyu gösterir.
- Kısa değerlerle gerçek değerler arasında böyle belirgin bir ayrım yoksa (ör. operatör
  temposuyla değişen süreler) hiçbir şey ayıklanmaz.
- Öneriler **alt %10**'dan hesaplanır: en kısa değerlerin %10'u, en az biri, dışarıda
  kalır. Tek aykırı ölçüm öneriyi belirleyemez.
- En az **10** gerçek çevrim yoksa öneri verilmez.
- Önerilen ayarla ajanın kaç sayacağı aynı kayıt üzerinde yeniden hesaplanır.

"AYNEN yapıştırılabilir" yalnız **gerçek iş sayısı verildiyse** ve önerilen ayarla sayım
ona eşitse denir. Süzgeci **gevşeten** öneri (ajanı daha çok saydırır) ayrıca yalnız
ajan mevcut ayarla gerçek işleri kaçırıyorsa girilir.

Gerçek iş sayısı verilmediyse hiçbir öneri yapıştırılmaz; özet "Kontrol icin is sayisini
girin" der. Ajanın, ölçümün ve önerinin aynı sayıyı bulması doğru saydıklarını
göstermez: örneğin 0,5 sn aktif, 0,1 sn boş, 0,5 sn aktif gelen iki gerçek vuruş kısa
kopmadan ayırt edilemez; o zaman ajan da ölçüm de öneri de yarı sayar. Bunu yalnız
gerçek iş sayısı ayırır.

Öneri kuralları (`ALCA_PULSE_MIN_INTERVAL_SECONDS` kuralı `install.sh` ile aynıdır):

| Ayar | Kural |
| --- | --- |
| `ALCA_PULSE_MIN_ACTIVE_SECONDS` | kesintisiz aktif sürenin alt %10'unun yarısı (ajan aktifliğin kesintisiz bu kadar sürmesini ister; kopmalı çevrimde en uzun kesintisiz parçaya bakılır). En uzun parazitten kısa kalırsa önerilmez |
| `ALCA_PULSE_REARM_SECONDS` | bekleme süresinin alt %10'unun yarısı, en çok 0,50. En uzun kopmadan kısa kalırsa önerilmez |
| `ALCA_PULSE_MAX_ACTIVE_SECONDS` | en uzun aktif sürenin 2 katı, en az 10 |
| `ALCA_PULSE_MIN_INTERVAL_SECONDS` | iki çevrim arasının alt %10'unun yarısı; 0,20'nin altına inilmez, yalnız çevrim 0,25 sn'den kısaysa yarısı |

Makinenin en kısa çevrimi 0,25 saniyeden kısaysa tek tek vuruş saymak hataya açıktır;
mümkünse makinenin kendi sayacı kullanılır.

Güncelleme öncesinde kuyruğa birikmiş sahte kayıtları yalnız gerektiğinde temizle:

```bash
sudo systemctl stop alca-pi-agent
sudo sqlite3 /var/lib/alca-pi-agent/machine_events.sqlite3 "DELETE FROM events;"
sudo systemctl start alca-pi-agent
```

## Süre Modu

Voltaj aktif kaldığı süre iş olarak sayılacak makinelerde:

```env
ALCA_MEASUREMENT_MODE=duration
ALCA_DURATION_UNIT=seconds
ALCA_MIN_DURATION_SECONDS=1.0
ALCA_DURATION_ACTIVE_LEVEL=high
ALCA_DURATION_START_STABLE_SECONDS=0.20
ALCA_DURATION_STOP_STABLE_SECONDS=0.20
ALCA_DURATION_DROPOUT_GRACE_SECONDS=1.50
ALCA_DURATION_DROPOUT_LOG_INTERVAL_SECONDS=30
ALCA_DAILY_RESET=true
```

Ajanın okuduğu değer 1 olunca (`high`) süre başlar; pull-up açıkken kontak kapalı = 1
okunur, yine `high` seçilir ("Pull-up ve okunan seviye"). Değer kısa süre 0'a düşüp
`ALCA_DURATION_DROPOUT_GRACE_SECONDS` dolmadan tekrar 1 olursa bu kopma
parazit kabul edilir ve çalışma bölünmez. Sinyal bu süre boyunca kesintisiz 0
kalırsa gerçek duruş kabul edilip tek kayıt olarak toplam süre gönderilir.
`quantity_delta` o çalışma periyodunun süresi, `counter_value` o günün toplam
çalışma süresidir. CRM, bu süre aralığını tablet oturumlarına göre ilgili
çalışanlara dağıtır; moladaki veya sonradan gelen çalışan önceki süreyi almaz.

Uzun süre kesintisiz çalışan makinelerde öndeğer `1.50` saniye uygundur.
Gerçek duruşların daha hızlı algılanması gerekiyorsa `0.75`, elektriksel
kopmalar daha uzunsa `2.00` denenebilir. Ajanın yok saydığı kopmalar
`journalctl` içinde 30 saniyede bir `duration input noise filtered` özeti
olarak görünür; her elektriksel kopma için ayrı log satırı üretilmez.

## Çok girişli (çok portlu) cihaz

Bir makinenin birden fazla sinyali tek Pi ile okunur: örneğin `a` parça sayım çıkışı,
`b` ikinci istasyonun sayım çıkışı, `c` makinenin çalışma süresi. Pi'de **tek ajan, tek
cihaz tokenı** vardır; her port (giriş) ayrı bir BCM pinine bağlanır, kendi modunda
(`pulse` / `duration`) ve kendi süzgeciyle okunur. Pi her girişin ham değerini ayrı
gönderir; birleştirme CRM'deki formülle yapılır.

### Kablolama

- Her giriş **ayrı bir BCM pinine** bağlanır. İki giriş aynı pini paylaşamaz (ajan böyle
  bir düzeni reddeder: aynı sinyal iki kez sayılırdı).
- GND ortaktır: bütün sinyallerin GND/Terra hattı Pi'nin GND pinlerinden birine gider
  (fiziksel 6, 9, 14, 20, 25, 30, 34, 39 hepsi aynı GND'dir). Optokuplör kartında her
  kanalın çıkış tarafı Pi'nin GND'sine bağlanır; makine tarafı yalıtılı kalır.
- Her giriş için "Kablolama kontrol listesi" ayrı ayrı geçerlidir (gerilim, pull-up/
  pull-down direnci, blendaj). Çok kanallı optokuplör kartı kullanılabilir.
- 24 V sinyal hiçbir pine doğrudan bağlanmaz; kural tek pindeki gibidir.

| | BCM (fiziksel pin) |
| --- | --- |
| Önerilen | 17 (11), 27 (13), 22 (15), 23 (16), 24 (18), 25 (22), 5 (29), 6 (31), 12 (32), 13 (33), 19 (35), 16 (36), 26 (37), 20 (38), 21 (40) |
| Kaçının | 2, 3 (3, 5: I2C, kartta kalıcı pull-up direnci var, boşta 1 okunur); 14, 15 (8, 10: seri konsol); 0, 1 (27, 28: kart kimliği); 7-11 (SPI açıksa); 4 (7: 1-Wire açıksa) |

Ajan "kaçının" satırındaki 0, 1, 2, 3, 14, 15 pinlerini kabul eder ama günlüğe uyarı yazar.

```text
Makine sinyal a (3.3V ya da optokuplör çıkışı) -> fiziksel pin 11 (GPIO17)
Makine sinyal b                                 -> fiziksel pin 15 (GPIO22)
Makine sinyal c (çalışma süresi)                -> fiziksel pin 16 (GPIO23)
Ortak GND / Terra                               -> fiziksel pin 9 (GND)
```

### Girişler yazılımda tanımlanır

`İmalat Yönetimi > Cihaz & Veri` ekranında cihaz açılır, **Girişler** bölümüne her port
için bir satır eklenir: kod (`a`, `b`, `c`; formül bu kodları kullanır), ad, BCM pini,
mod (`pulse` / `duration`) ve gerekirse ayarlar (`agent_params`, aşağıda). Pi'deki
`/etc/alca-pi-agent.env`'e dokunulmaz: CRM adresi ve token yeter.

Formül CRM'de, girişlerin kodlarıyla yazılır; örnek fikirler:

| Formül | Ne zaman |
| --- | --- |
| `a + b` | iki ayrı çıkışın işi aynı sayaca toplanır |
| `a × 4` | bir vuruş 4 parça demek (kalıpta 4 göz) |
| `a × b` | bir girişin sayısı öbürüyle çarpılır (ör. vuruş × kat sayısı) |
| `a × en / 1000` | vuruş, ürünün eniyle (mm) metreye ya da m²'ye çevrilir |

Formül değişince Pi'de hiçbir şey değişmez; Pi yalnız girişlerin ham değerini gönderir.

### Ajan ne yapar

Ajan giriş düzenini `POST /api/production/pi/config/` ile CRM'den alır (gövdede yalnız
token; token hiçbir günlük satırına yazılmaz). Son geçerli cevap kuyruk dosyasının
yanında saklanır: `/var/lib/alca-pi-agent/machine_events.sqlite3.config.json` (token
değil, tokenın özeti; başka bir cihazın tokenına aitse kullanılmaz).

| Durum | Ajan |
| --- | --- |
| CRM'de giriş tanımlı değil | eskisi gibi **tek pin** (`ALCA_GPIO_BCM`, `ALCA_MEASUREMENT_MODE`); kayıtta `input` yok |
| CRM sürümü bu adresi bilmiyor (404/405) | tek pin, eskisi gibi |
| Girişler tanımlı | her giriş kendi okuyucusuyla; kayıt `input` koduyla gider |
| Açılış, önbellek var | önbellekteki düzenle **hemen** başlar (sayım ağı beklemez); CRM cevabı gelince sürüm farklıysa geçer |
| Açılış, önbellek yok, CRM'e ulaşılamıyor | `ALCA_HTTP_TIMEOUT` (5 sn) bekler, sonra tek pinle başlar; cevap gelince geçer |
| CRM tokenı tanımıyor (403) ya da geçici hata | mevcut düzen sürer, günlüğe bir kez uyarı |
| CRM'deki düzen kullanılamaz (aynı pin iki girişte, bozuk ayar, geçersiz pin) | düzen **bütünüyle** reddedilir, mevcut düzen sürer; günlükte `HATA: CRM'deki giris duzeni kullanilamadi` |

Düzen açılışta ve `ALCA_CONFIG_REFRESH_SECONDS` aralıkla (öndeğer 300 sn, en az 30;
`0` = yalnız açılışta) yeniden sorulur. Sürüm (`config_version`) değişince yalnız ayarı
değişen ya da kalkan girişin okuyucusu durdurulur, pini bırakılır, sonra yenisi açılır;
değişmeyen giriş kesintisiz sayar. Kuyruktaki kayıtlara dokunulmaz, ölçüm iki kez
yazılmaz. Süre girişi ayar değiştiği an çalışıyorsa o ana kadarki süre kaydedilir
(`duration.cut_by_reconfigure: true`); servis durdurulurken davranış eskisi gibidir.

Her girişin günlük sayacı ve sıra numarası (`counter.total`, `counter.daily_sequence`)
kendinedir; kayıt anahtarı giriş kodunu taşır, iki girişin kaydı çakışmaz. Kuyruk,
gönderici, kilit ("Tek ajan kuralı") ve yeniden deneme bütün girişler için ortaktır.
Güncellemeden önce kuyruğa girmiş kayıtlar (`input` alanı yok) aynen gönderilir.

Günlükte (`journalctl -u alca-pi-agent`) düzen `giris duzeni: TEK PIN ...` ya da
`giris duzeni: COK GIRISLI, 3 giris (surum ...): a=GPIO17 ...` satırıyla, her girişin
satırları `[a] pulse delta=...` biçiminde görünür.

### `agent_params`: girişin ayarları

Her girişin ayarı Pi'deki ayar dosyasının değerleriyle (`ALCA_PULSE_*`,
`ALCA_DURATION_*`, öndeğerler aynı) başlar; girişin `agent_params`'ında verilen anahtar
yalnız o girişte onu ezer. Anahtar, ayar dosyasındaki adın `ALCA_` öneksiz küçük harfli
hâlidir (birebir): `ALCA_PULSE_EDGE` → `pulse_edge`. Ayar dosyasındaki ad
(`ALCA_PULSE_EDGE`) da kabul edilir. Anlamları "Pulse Modu" ve "Süre Modu"
bölümlerindeki gibidir; değerler de ölçerek bulunur ("Ayarı ölçerek bulmak").

| Anahtar | Ayar dosyasındaki ad | Değer |
| --- | --- | --- |
| `pull_up` | `ALCA_PULL_UP` | `true` / `false` |
| `poll_interval_seconds` | `ALCA_POLL_INTERVAL_SECONDS` | saniye, 0'dan büyük |
| `pulse_edge` | `ALCA_PULSE_EDGE` | `rising` / `falling` (`both` = `rising`) |
| `pulse_min_active_seconds` | `ALCA_PULSE_MIN_ACTIVE_SECONDS` | saniye |
| `pulse_rearm_seconds` | `ALCA_PULSE_REARM_SECONDS` | saniye |
| `pulse_max_active_seconds` | `ALCA_PULSE_MAX_ACTIVE_SECONDS` | saniye |
| `pulse_min_interval_seconds` | `ALCA_PULSE_MIN_INTERVAL_SECONDS` | saniye |
| `pulse_capture_seconds` | `ALCA_PULSE_CAPTURE_SECONDS` | saniye (0 = kapalı; "Kısa titreşim yakalama") |
| `pulse_min_cycle_seconds` | `ALCA_PULSE_MIN_CYCLE_SECONDS` | saniye (0 = kapalı; "En kısa iş") |
| `duration_unit` | `ALCA_DURATION_UNIT` | `seconds` / `minutes` |
| `min_duration_seconds` | `ALCA_MIN_DURATION_SECONDS` | saniye |
| `duration_active_level` | `ALCA_DURATION_ACTIVE_LEVEL` | `high` / `low` |
| `duration_start_stable_seconds` | `ALCA_DURATION_START_STABLE_SECONDS` | saniye |
| `duration_stop_stable_seconds` | `ALCA_DURATION_STOP_STABLE_SECONDS` | saniye |
| `duration_dropout_grace_seconds` | `ALCA_DURATION_DROPOUT_GRACE_SECONDS` | saniye |
| `duration_dropout_log_interval_seconds` | `ALCA_DURATION_DROPOUT_LOG_INTERVAL_SECONDS` | saniye |
| `daily_reset` | `ALCA_DAILY_RESET` | `true` / `false` |

Pin ve mod girişin kendi alanlarıdır (`gpio_bcm`, `mode`); `agent_params`'ta verilmez.
Listede olmayan anahtar (ör. yazım hatası, `bounce_seconds`) yok sayılır ve günlüğe
uyarı yazılır. Bilinen anahtarın bozuk değeri (ör. `pulse_edge: "yukari"`, eksi süre)
bütün düzeni reddettirir: yanlış süzgeçle saymaktansa mevcut düzen sürer. Örnek
(NO kuru kontak pin ile GND arasında; pull-up açıkken kontak kapalı = 1, kenar `rising`):

```json
{"code": "b", "name": "Kesim", "gpio_bcm": 22, "mode": "pulse",
 "agent_params": {"pull_up": true, "pulse_edge": "rising", "pulse_rearm_seconds": 0.35}}
```

`pull_up: true` ile `pulse_edge: "falling"` (ya da süre girişinde
`duration_active_level: "low"`) yalnız NC kontakta doğrudur, NO kontakta terstir; CRM
ekranı bu birleşimde kontak tipini sorgulatan bir not gösterir, ajan kanıt görürse
günlüğe yazar ("Pull-up ve okunan seviye").

### Kısa titreşim yakalama (`pulse_capture_seconds`)

Bazı makinelerde röle işte tek, temiz bir vuruş vermez: bobin titreşir, kontak bir
iş boyunca milisaniyenin altında defalarca açılıp kapanır ve titreşimler arasında
birkaç saniyelik kesintiler olur (27.11.2026, kilit açma makinesi: bir iş 21 sn'ye
yayılmış 8 titreşim, aralarında 7 sn'ye varan boşluk). Yoklama (`poll_interval_seconds`)
bu titreşimlerin yalnız bir kısmını, tek örnekte görür; dedektör tek örneği kararlı
saymadığı için iş sayılmaz. `pulse_capture_seconds` > 0 iken ajan pinin aktif kenarını
**kesmeyle** (gpiozero geri çağrısı, çekirdek kenar olayı) yakalar ve aktif seviyeyi bu
kadar saniye uzatır. Titreşimleri tek işe toplayan `pulse_rearm_seconds`'tır: aralarında
ondan kısa boşluk olan bütün titreşimler (7–8 tane de olsa) **1 iş** sayılır, iş son
titreşimden `pulse_rearm_seconds` sonra kaydedilir. Örnek ayar:

```json
{"pull_up": true, "pulse_edge": "falling", "poll_interval_seconds": 0.001,
 "pulse_min_active_seconds": 0.001, "pulse_capture_seconds": 0.05,
 "pulse_rearm_seconds": 10, "pulse_max_active_seconds": 3600, "pulse_min_interval_seconds": 2}
```

`pulse_rearm_seconds` iş içindeki en uzun kesintiden uzun, iki iş arasındaki en kısa
boşluktan kısa olmalıdır; bunu `diagnose_gpio.py` ile birkaç iş ölçerek bulun.
Günlükte `capture=0.05s` görünür; arka uç kenar olayını desteklemezse ajan bunu
günlüğe yazar ve yoklamayla okumaya devam eder.

### En kısa iş (`pulse_min_cycle_seconds`)

Kesintiler `pulse_rearm_seconds` ile tek işe birleştikten sonra aktifliği bu kadar
saniyeden kısa kalan çevrim **sayılmaz** (günlükte `pulse ignored reason=too_short`).
İşten bağımsız tek kısa sinyal (başlatma, sıkıştırma, parazit) parça sayılmasın diye
(02.12.2026, kilit açma makinesi: gerçek kapı 26–36 sn sinyal veriyor, işten ayrı 0,1
sn'lik tek sinyaller günlük sayımın üçte birini kapı diye sayıyordu; ayar 3 sn). Gerçek
işin en kısa süresinden kısa verilir; 0 = kapalı (öndeğer, eski davranış). Günlükte
`min_cycle=3.0s` görünür.

### Doğrulama

`diagnose_gpio.py` önbellekteki düzeni okur: `--pin` verilmezse **bütün girişleri
birlikte**, her birini ajanın o girişe uyguladığı ayarla izler (satırlar `[a GPIO17]`
etiketiyle). Pi güncellendikten ve ajan CRM'den düzeni bir kez aldıktan sonra:

1. `sudo systemctl stop alca-pi-agent`
2. Makine kapalı: `sudo python3 /opt/alca-pi-agent/diagnose_gpio.py --is-sayisi 0`;
   hiçbir girişte `SAYILDI` satırı olmamalı.
3. Makine gerçek işle çalışırken: `sudo python3 /opt/alca-pi-agent/diagnose_gpio.py`;
   çıkışta her vuruş girişi için iş sayısı sorulur (ya da baştan `--is-sayisi 20,80`,
   pinlerin ekrandaki sırasıyla; tek değer her girişe geçer). Özet her giriş için
   ayrıdır. Süre girişinde iş sayısı sorulmaz, vuruş ayarı önerilmez; özet ajanın kaç
   çalışma dönemi ve toplam kaç saniye kaydedeceğini yazar.
4. Tek giriş: `--pin 22` (pin bir girişe aitse o girişin ayarıyla). Elle birkaç pin:
   `--pin 17,22`. Öneriler o girişin `agent_params`'ına girilir (ayar dosyasına değil).
5. `sudo systemctl start alca-pi-agent`, sonra günlükte `giris duzeni: COK GIRISLI` satırı
   ve giriş başına gönderim:
   `sqlite3 /var/lib/alca-pi-agent/machine_events.sqlite3 "select json_extract(payload,'$.input'), count(*) from event_log where status='sent' group by 1;"`

### Sahadaki Pi'yi güncelleyip iki port açmak

1. Pi'de: `cd ~/alca-pi-agent && bash update.sh`. Çıktıda `Kurulu ajan surumu:
   2026.11.23` (ya da daha yeni) görünmeli. Bu adımdan sonra Pi eskisi gibi tek pinle
   sayar.
2. İkinci sinyal ayrı bir pine (ör. GPIO22, fiziksel 15) bağlanır, GND ortak.
3. CRM'de cihazın Girişler bölümüne iki satır: `a` = mevcut pin (ör. GPIO27), `b` =
   GPIO22; modları ve gerekiyorsa `agent_params`.
4. Ajan değişikliği en geç `ALCA_CONFIG_REFRESH_SECONDS` (5 dk) içinde alır; hemen
   almak için `sudo systemctl restart alca-pi-agent`. Günlükte `giris duzeni: COK
   GIRISLI, 2 giris` görünmeli.
5. "Doğrulama" adımlarıyla iki portun da doğru saydığı denetlenir.

## Saat

Pi'de pilli saat yoktur. Açılışta saat, son kayıtlı değerden başlar ve internet gelip
eşitlenene kadar geride kalır. O arada ölçülen vuruşun zamanı yanlış olabilir.

- Servis `After=time-set.target` ile saatin kabaca kurulmasını bekler, ama internetten
  eşitlenmesini **beklemez**: internet yokken de vuruşlar sayılıp kuyruğa yazılmalı.
- Bu yüzden `systemd-time-wait-sync` servisini AÇMAYIN. Açılırsa ajan internet gelene
  kadar hiç başlamaz; o arada gelen vuruşlar sayılmaz, kuyruğa bile yazılmaz.
- Bunun yerine ajan saati kendisi izler ve her kayda iki bilgi ekler:
  `clock_synced` (ölçüm anında saat internetten eşitlenmiş miydi) ve
  `queue_age_seconds` (ölçümden gönderime geçen süre, saatin sıçramasından
  etkilenmeyen iç sayaçla). CRM ölçüm zamanını bunlarla düzeltebilir.
- Kontrol: `timedatectl` → `System clock synchronized: yes`. Eşitlenmemişse ajanın
  günlüğünde (`journalctl -u alca-pi-agent`) bir kez uyarı görünür.

## Tek ajan kuralı

Aynı Pi'de iki ajan aynı makineyi okursa her vuruş iki kez sayılır. Ajan açılışta
kuyruk dosyasının yanındaki kilidi alır
(`/var/lib/alca-pi-agent/machine_events.sqlite3.lock`). Kilit başkasındaysa ikinci
kopya hiçbir şey okumadan, nedenini yazarak çıkar. Ajan durunca ya da çökünce kilit
kendiliğinden bırakılır; kilit dosyasını silmek gerekmez.

Kilit, bu sürümden önceki (kilitsiz) bir ajanı durduramaz. Eski kurulumdan kalma bir
kopya elle ya da başka bir servisle çalışıyorsa `pgrep -af alca_pi_agent` birden fazla
satır verir; `update.sh` bunu görünce uyarır.

## Yerel Log ve Kuyruk

Son gönderimleri görmek:

```bash
sqlite3 /var/lib/alca-pi-agent/machine_events.sqlite3 \
  "select id,status,response_code,created_at,sent_at from event_log order by id desc limit 20;"
```

Gönderilemeyen kuyruk:

```bash
sqlite3 /var/lib/alca-pi-agent/machine_events.sqlite3 \
  "select id,idempotency_key,attempts,last_error,created_at from events order by id;"
```

Ajan, gönderim hatalarında aynı kaydı sürekli göndermek yerine geri çekilerek
yeniden dener. Ağ hataları `ALCA_SEND_RETRY_BASE_SECONDS` ile başlar; 400/403
gibi CRM doğrulama hataları `ALCA_SEND_RETRY_VALIDATION_SECONDS` ile başlar;
tüm beklemeler `ALCA_SEND_RETRY_MAX_SECONDS` ile sınırlanır. Böylece aktif iş
henüz seçilmemişken veya CRM geçici olarak meşgulken sunucuya gereksiz istek
yükü binmez.

## Ajanın gönderdiği alanlar

| Alan | Anlamı |
| --- | --- |
| `quantity_delta`, `counter_value` | bu kaydın miktarı (vuruşta 1, sürede saniye) ve günün toplamı |
| `counter` | `total`, `delta`, `daily_sequence` (günün kaçıncı kaydı), `mode`, `unit` |
| `counter_day` | sayacın günü (Pi saatiyle) |
| `timestamp` | ölçüm anı, Pi saatiyle (UTC) |
| `pulse` / `duration` | vuruşta `edge`, `active_seconds`; sürede başlangıç, bitiş, saniye ve süzülen kopmalar |
| `gpio`, `host`, `note`, `idempotency_key` | pin bilgisi, Pi'nin adı, not, kayıt anahtarı |
| `input` | yalnız çok girişli cihazda: kaydı ölçen girişin kodu (`a`, `b`, ...). `gpio` o girişin pini; `counter` (toplam, sıra) o girişindir; kayıt anahtarı giriş kodunu taşır. Tek pinli cihazda alan yoktur ("Çok girişli (çok portlu) cihaz") |
| `agent_version` | kaydı **gönderen** ajanın sürümü. Alan yoksa kaydı 2026-09-30 öncesi bir ajan gönderdi |
| `measured_by_version` | vuruşu **ölçen** ajanın sürümü; ölçüm anında kuyruğa yazılır. `null` = ölçüm, bu alanı bilmeyen (2026-09-30 öncesi) bir ajanın kuyruğundan kaldı ve güncellemeden sonra gönderildi |
| `clock_synced` | ölçüm anında Pi saati internetten eşitlenmiş miydi: `true` / `false`; `null` = bilinmiyor |
| `queued_at` | kaydın kuyruğa girdiği an (Pi saati) |
| `sent_at` | bu gönderimin anı (Pi saati). `CRM saati − sent_at` Pi saatinin sapmasını verir |
| `attempts` | bu gönderim kaçıncı deneme (ilk gönderimde 1) |
| `queue_age_seconds` | ölçümden bu gönderime geçen süre (sn), Pi saatinin sıçramasından etkilenmez. Pi arada yeniden başladıysa gönderilmez |

`agent_version`, `sent_at`, `attempts` ve `queue_age_seconds` her denemede yeniden
hesaplanır; kuyruktaki ölçüm (`measured_by_version` dahil) değişmez. Pi internetsizken
eski ajanın biriktirdiği kayıt `update.sh`'den sonra yeni ajanla gider: `agent_version`
yeni sürümü, `measured_by_version` ise `null` gösterir. "Sahada eski ajan mı saydı?"
sorusunun cevabı `measured_by_version`'dadır, `agent_version`'da değil. Aynı kaydın iki
kez yazılmasını `idempotency_key` önler, o değişmez.
Yeni alanların hiçbiri CRM'in olay zamanı için okuduğu adları (`occurred_at`,
`timestamp`, `time`, `created_at`) kullanmaz.

### Kaydı hangi ajan ölçtü?

CRM (cihaz ekranındaki "eski Pi yazılımı" uyarısı, sahte vuruş teşhisi) bu sırayla okur:

1. `measured_by_version` doluysa kaydı o sürüm ölçtü.
2. `measured_by_version` var ama `null` ise ölçüm 2026-09-30 öncesi bir ajanın
   kuyruğundan kaldı, güncellemeden sonra yeni ajanla gönderildi. Daha eski dönemi
   3. maddedeki şekil söyler.
3. `measured_by_version` da `agent_version` da yoksa kaydı 2026-09-30 öncesi bir ajan
   ölçüp gönderdi. Daha eski dönemi ayırmak için ÖNCE `counter.mode`'a bakılır (her
   sürüm yazar):
   - `pulse`: `pulse` alanı yoksa Temmuz 2026 (`391b844`) öncesi `when_pressed`
     ajanıdır; onda `ALCA_BOUNCE_SECONDS` gpiozero `Button`'ın `bounce_time` değeriydi.
     `pulse` alanı varsa çevrim süzgeçli ajandır (`391b844` ve sonrası).
   - `duration`: `pulse` alanı hiçbir sürümde yazılmaz; yokluğu burada eski ajan demek
     DEĞİLDİR. `duration.validated_cycle` varsa 24 Temmuz 2026 (`4a90800`) ve sonrası
     süzgeçli süre ajanıdır; yoksa daha eski süre ajanıdır.
   - `counter.mode` ya da `host` yoksa kayıt ajandan gelmemiştir (ör. aşağıdaki elle
     deneme; ajan ikisini de her sürümde yazar); sınıflanmaz.

## Manuel API Testi

Pulse örneği:

```bash
curl -X POST "https://crm.firmaniz.com/api/production/pi/events/" \
  -H "Content-Type: application/json" \
  -d '{
    "token": "CRMDEKI_CIHAZ_TOKENI",
    "event_type": "quantity",
    "quantity_delta": 1,
    "counter_value": 1,
    "counter": {"total": 1, "delta": 1, "mode": "pulse"},
    "gpio": {"bcm": 17, "physical_pin": 11, "gnd_physical_pin": 9},
    "timestamp": "2026-06-26T12:00:00Z",
    "idempotency_key": "manual-pulse-test-1"
  }'
```

Süre örneği:

```bash
curl -X POST "https://crm.firmaniz.com/api/production/pi/events/" \
  -H "Content-Type: application/json" \
  -d '{
    "token": "CRMDEKI_CIHAZ_TOKENI",
    "event_type": "quantity",
    "quantity_delta": 12.4,
    "counter_value": 58.7,
    "counter": {"total": 58.7, "delta": 12.4, "mode": "duration", "unit": "seconds"},
    "duration": {"seconds": 12.4},
    "gpio": {"bcm": 17, "physical_pin": 11, "gnd_physical_pin": 9},
    "timestamp": "2026-06-26T12:00:00Z",
    "idempotency_key": "manual-duration-test-1"
  }'
```

Tablet kullanılmayan özel bir kurulumda hedef iş payload ile sabitlenecekse `line_id` ekle:

```json
{"line_id": 123}
```

## Cloudflared Gerekir mi?

Pi, `https://crm.firmaniz.com` veya kullanılacak CRM alan adına doğrudan çıkabiliyorsa Cloudflared gerekmez. CRM yalnız iç ağda kalacaksa veya Pi doğrudan erişemeyecekse Cloudflared/Tailscale/WireGuard gibi bir tünel kurulabilir. Bu ajan için en temiz yapı Pi'nin HTTPS üzerinden CRM API'ye outbound istek atmasıdır.
Pi'ye yönetim için uzaktan bağlanmak (ana sunucudan SSH) ayrı bir konudur: "Uzaktan
erişim (VPN)".
