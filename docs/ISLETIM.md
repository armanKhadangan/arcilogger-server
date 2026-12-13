# ARCILOGGER işletim kılavuzu

> English: [OPERATIONS.md](OPERATIONS.md). Kurulum: [KURULUM.md](KURULUM.md); kurulumdan sonraki
> ilk adımlar: [ILK-ADIMLAR.md](ILK-ADIMLAR.md).
>
> ARCILOGGER, **5651 yükümlülüklerini desteklemek için tasarlanmıştır**; hukuki uygunluk iddiasında
> bulunmaz. Saklama süresi, kayıt düzeni ve bir sunucu değişikliğinde eski sunucudaki kayıtların ne
> olacağı için hukuk müşavirinize danışın.

Bu belge kurulumdan sonraki düzenli işleri bir araya getirir: neyin kendiliğinden çalıştığı,
yöneticinin her gün, her hafta, her ay ve her yıl neye baktığı, bir uyarının nerede açıklandığı,
sunucunun nasıl değiştirildiği ve bir Windows 11 bilgisayardan Windows Server'a nasıl geçildiği.
Ayrıntıları kopyalamaz: her adım, dayandığı belgenin bölümüne bağlanır. Bir bölüm ile bu belge
çelişirse bağlanan bölüm geçerlidir.

Komutlar sunucuda, **yönetici olarak açılmış Windows PowerShell** penceresinde çalışır;
ARCILOGGER programları `PATH` üzerinde değildir. Pencereyi açınca bir kez şunları yazın
([ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 0):

```powershell
$arci   = "C:\Program Files\ARCILOGGER\venv\Scripts"
$cfg    = "C:\ProgramData\ARCILOGGER\arcilogger.toml"
$core   = "$arci\arcilogger-core.exe"
$db     = "$arci\arcilogger-db.exe"
$worker = "$arci\arcilogger-worker.exe"
```

Veri klasörü bu belgede `D:\ARCILOGGER`'dır; `D:` sürücüsü olmayan bir bilgisayarda kurulum
`C:\ARCILOGGER` kullanır ([KURULUM.md](KURULUM.md) bölüm 17, "Tek disk").

## 1. Kendiliğinden çalışanlar: zamanlanmış görevler

Kurulum, Görev Zamanlayıcı'nın `\ARCILOGGER\` klasörüne şu görevleri kurar. Saatler sunucunun
saatidir; kaçırılan bir çalışma, sunucu açılınca olabildiğince çabuk yapılır
([ARCHITECTURE.md](ARCHITECTURE.md), "Scheduled tasks"). Her görevin durumu web arayüzünde
**Sistem → Zamanlanmış görevler** bloğunda görünür ([UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 4.6).

| Görev | Ne zaman | Ne yapar | Sonucu nerede görülür |
|---|---|---|---|
| `Seal` | Her gün 00:10'dan sonra 5 dakikada bir; bekleyen gün yoksa hemen biter | Kapanan günleri sıkıştırır, özetler, zincirler, zaman damgası alır ve doğrular | Mühürleme sayfası, `& $core status`, `D:\ARCILOGGER\logs\core.log` ([ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 3) |
| `ClockCheck` | Saatte bir, 00:05'ten başlayarak | Sunucu saatinin sapmasını ölçer | Uyum Durumu kart 6 ([UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 2.6) |
| `CrlFetch` | Her gün 00:30 | Zaman damgası sertifikalarının iptal listelerini (SİL) indirir, doğrular ve saklar | `& $core crl status` ([ZAMAN-DAMGASI.md](ZAMAN-DAMGASI.md) bölüm 4.1) |
| `Replica` | Saatte bir, 00:40'tan başlayarak | Mühürlü günleri ikinci konuma (`[replica] target`) kopyalar ve özetleri doğrular; ayarlıysa yedekleri de NAS'a kopyalar | Uyum Durumu kart 9, Ayarlar → Yedekleme ([YEDEKLEME.md](YEDEKLEME.md) bölüm 4.1) |
| `VerifyDaily` | Her gün 01:00 | Son iki mühürlü günü ve zinciri doğrular | Uyum Durumu kart 2 ve 3 |
| `Backup` | Her gün 01:40 | Veritabanını yedekler, yedeği denetler, eski yedekleri saklama kuralına göre siler | `D:\ARCILOGGER\state\backup\last.json` ([YEDEKLEME.md](YEDEKLEME.md) bölüm 2) |
| `Retention` | Her gün 02:00 | Saklama süresi dolan günleri imha tutanağıyla siler; saklama kapalıyken (varsayılan) hiçbir şey yapmaz | Uyum Durumu kart 4 ([UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 2.4) |
| `Renew` | Her gün 02:30 | Sertifikasının bitişi yaklaşan damgaları yeniden damgalar; bir çalışma en çok bir damga alır | `D:\ARCILOGGER\state\renewal\renewal.json` ([ZAMAN-DAMGASI.md](ZAMAN-DAMGASI.md) bölüm 3) |
| `VerifyWeekly` | Her pazar 03:00 | Son 90 günü doğrular | Sistem → Zamanlanmış görevler |
| `VerifyMonthly` | Her ayın 1'i 04:00 | Bütün zinciri ham veriyle birlikte doğrular; sonuç bir sonraki manifeste mühürlenir | Uyum Durumu kart 3 ([UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 2.3) |
| `Credit` | Her gün 06:00 | Kamu SM kontörünü sorgular, eşiğin altında uyarır; sağlayıcı `zamane` değilken Sistem sayfası görevi "Kullanılmıyor" gösterir | Uyum Durumu kart 5 ([UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 2.5) |
| `Requests` | Olay 4111 ile ve 5 dakikada bir | Web arayüzünden istenen işleri çalıştırır (kontör sorgusu, damga testi, replika testi) | İsteği veren sayfa ([AYARLAR.md](AYARLAR.md) bölüm 3) |
| `ApplySystem` | Olay 4101 ile ve 5 dakikada bir | Güvenlik duvarının syslog kurallarını ve Windows Saati kaynaklarını yapılandırmayla eşitler | Sistem → Zamanlanmış görevler; eşitleyemezse `R20-admin` ([AYARLAR.md](AYARLAR.md) bölüm 8) |

Worker hizmeti de kendi işlerini çalıştırır; örneğin veritabanı penceresi işi `db.window` her gece
01:00'den sonra, yedekten önce çalışır ([YEDEKLEME.md](YEDEKLEME.md) bölüm 2). Görevlerin
Görev Zamanlayıcı'daki son sonucu sunucuda:

```powershell
Get-ScheduledTask -TaskPath \ARCILOGGER\ | Get-ScheduledTaskInfo | Format-Table TaskName, LastRunTime, LastTaskResult, NextRunTime
```

## 2. Her gün

Tam liste ve her kontrolün ayrıntısı [ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 9'dadır. Kısaca:

1. **Uyum Durumu** sayfası: on kartın her biri neyi denetlediğini ve **Sorun** ya da **Dikkat**
   gösterdiğinde ne yapılacağını söyler ([UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 2).
2. **Panel** ve **Güvenlik** sayfası: yeni uyarıları inceleyin; üzerinde çalıştığınız uyarıyı
   **İnceleniyor** yapın (sorun sürerken kapatılan bir uyarının yerine yenisi açılır;
   [ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 7, [UYARILAR.md](UYARILAR.md) bölüm 8).
3. **Mühürleme** sayfası: dünkü gün "doğrulandı" mı, kırmızı "test damgası" uyarısı ya da yasal
   geçerlilik şeridi var mı ([ZAMAN-DAMGASI.md](ZAMAN-DAMGASI.md) bölüm 5).
4. **Kaynaklar** sayfası: her beklenen kaynak "Etkin" mi; "Sessiz" ya da "Hiç mesaj gelmedi"
   görünen bir kaynağın cihazını ve bağlantısını denetleyin.
5. **Gece yedeği:** `last.json` içinde `"ok": true` ve bugünün tarihi
   ([YEDEKLEME.md](YEDEKLEME.md) bölüm 2).

`R15`, `R20-seal`, `R20-seal-config`, `R20-seal-skip`, `R20-clock`, `R20-verify`, `R20-spool` ve
`R20-disk` uyarıları **aynı gün** incelenmelidir ([ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 9).
E-posta ayarlıysa yüksek ve kritik uyarılar e-postayla da gelir; gelmiyorsa `R20-email` uyarısına
bakın ([UYARILAR.md](UYARILAR.md) bölüm 4). Sunucuda aynı kontroller:

```powershell
& $core status                         # pending_days, last_sealed_day, legal_grade, credit
Get-Service Arci* | Format-Table Name, Status
& $worker alerts list --open           # açık uyarılar
Get-Content D:\ARCILOGGER\state\backup\last.json
Get-Volume D | Format-Table DriveLetter, SizeRemaining, Size
```

Sunucuda Administrators grubundan bir hesapla oturum açınca kendiliğinden açılan **ARCILOGGER
Durum** penceresi hizmetleri, log akışını, son mührü ve veri diskindeki boş yeri web arayüzünü
açmadan gösterir ([KURULUM.md](KURULUM.md) bölüm 12.1).

## 3. Her hafta

- **Haftalık doğrulama:** `VerifyWeekly` görevinin (pazar 03:00) sonucu, Sistem → Zamanlanmış
  görevler'de ya da yukarıdaki `Get-ScheduledTask` komutuyla ([ILK-ADIMLAR.md](ILK-ADIMLAR.md)
  bölüm 9).
- **Kontör:** Kamu SM kullanılıyorsa `& $core credit` ya da Mühürleme sayfasında **Kontör
  sorgula**; kalan kontör ve tahmini gün sayısı Uyum Durumu kart 5'tedir
  ([UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 2.5). ARCILOGGER TÜRKTRUST bakiyesini sorgulamaz:
  bakiyeyi TÜRKTRUST'ın portalından izleyin ([turktrust.md](turktrust.md) bölüm 7).
- **Disk:** boş alan ve Sistem sayfasındaki disk tahmini ([UYUM-DURUMU.md](UYUM-DURUMU.md)
  bölüm 4.2; ayrıca bölüm 7).
- **Yedeklerin sunucu dışı kopyası:** yedekler veritabanıyla aynı diskte durur. **Ayarlar →
  Yedekleme → Yedeklerin NAS kopyası** (`[backup] mirror_target`) ayarlıysa Replika görevi yeni
  yedekleri kendisi kopyalar; sonucunu aynı sayfada denetleyin. Ayarlı değilse yedekleri haftada
  bir, yan dosyalarıyla birlikte harici bir diske ya da bir NAS'ta ayrı bir paylaşıma kopyalayın
  ve her kopyanın SHA-256'sını sunucu dışında kaydedin ([YEDEKLEME.md](YEDEKLEME.md) bölüm 4 ve
  4.1).

## 4. Her ay ve üç ayda bir

- **Her ay:** `VerifyMonthly` görevinin (ayın 1'i, 04:00) sonucu: bütün zincirin ham veriyle
  birlikte doğrulanması ([ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 9).
- **Kanıt paketleri** sunucuda 30 gün tutulur, saklanan resmî raporlar silinmez
  ([YEDEKLEME.md](YEDEKLEME.md) bölüm 1): bir talep için oluşturduğunuz paketi bu süre içinde
  indirip talebin dosyasına koyun.
- **Üç ayda bir: geri yükleme tatbikatı.** Sunucu dışındaki en yeni yedek kopyasını bir deneme
  veritabanına geri yükleyin, birkaç tabloyu sayın, deneme veritabanını silin ve sonucu yazın
  ([YEDEKLEME.md](YEDEKLEME.md) bölüm 6). Tatbikat canlı veritabanına dokunmaz.

## 5. Her yıl ve süresi dolan şeyler

| Ne | Ne zaman | Nereden görülür | Ne yapılır |
|---|---|---|---|
| Dinî bayramların tarihleri (`usage.holidays`) | Her yıl, yeni yılın tarihleri belli olunca | **Ayarlar → Uygulama ayarları → Kullanım analizi** grubundaki tatil listesi ([AYARLAR.md](AYARLAR.md) bölüm 1) | ARCILOGGER yalnızca sabit tarihli resmî tatilleri getirir; Ramazan ve Kurban Bayramı'nın günlerini her yıl `YYYY-AA-GG` olarak ekleyin ([KULLANIM.md](KULLANIM.md) bölüm 2.5). Liste kullanım analizinin mesai dışını, `R04` kuralının mesai saatlerini ([UYARILAR.md](UYARILAR.md) bölüm 9) ve (`alerts.filter_skip_holidays` açıkken) içerik filtresi kaydının beklendiği günleri, yani Uyum Durumu kart 7'yi ve `R20-filter` uyarısını etkiler ([AYARLAR.md](AYARLAR.md) bölüm 1, [UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 2.7) |
| Lisansın bakım süresi | Yıllık bakımın bitişi; `R20-license-maintenance` 30 gün önceden bildirir | Ayarlar → Lisans; Sistem → Sürüm ve güncelleme | Bakım bitince lisans geçerli kalır, ancak bakım tarihinden sonra yayımlanan sürümler ücretli modülleri açmaz ([LISANS.md](LISANS.md) bölüm 5 ve 7). Süreli bir lisansın sonu 14 gün önceden `R20-license` ile bildirilir |
| Zaman damgası (TSA) sertifikasının bitişi | Uyum Durumu kart 5, sertifikanın bitişine 180 gün kalınca **Dikkat** gösterir | Uyum Durumu kart 5, Mühürleme sayfasındaki günün ayrıntısı | `Renew` görevi damgaları bitişten `[tsa] renew_before_days` (180) gün önce kendisi yeniden damgalar; görevin çalıştığını denetleyin ve neyin yenileneceğini `& $core renew --dry-run` ile görün. Yenilenmeyen damgalar için `R20-renewal` ve `R20-cert` açılır ([ZAMAN-DAMGASI.md](ZAMAN-DAMGASI.md) bölüm 3 ve 6) |
| Kamu SM kontörü | Kalan kontör `[tsa] credit_alert_threshold` (500) eşiğine inince `R20-credit` | Uyum Durumu kart 5 (kalan kontör, tahmini gün) | Kontör `zdportal.kamusm.gov.tr` üzerinden satın alınır; en az 10.000 kontör satılır ve kontörün süresi dolmaz ([kamusm.md](kamusm.md) bölüm 1). Kullanım günde bir damga ile imha tutanakları ve yenilemelerdir ([kamusm.md](kamusm.md) bölüm 2, [ZAMAN-DAMGASI.md](ZAMAN-DAMGASI.md) bölüm 3.1). TÜRKTRUST'ta bakiye ARCILOGGER'dan izlenemez; bitince mühürleme başarısız olur ve `R20-seal` açılır ([turktrust.md](turktrust.md) bölüm 7) |
| Web arayüzünün kök sertifikası (Caddy CA) | Kurulumdan yaklaşık 10 yıl sonra ([KURULUM.md](KURULUM.md) bölüm 8) | Kök sertifika dosyası `C:\ProgramData\ARCILOGGER\caddy-root.crt` | Bitiş tarihini kurulumdan sonra not edin: `([System.Security.Cryptography.X509Certificates.X509Certificate2]::new("C:\ProgramData\ARCILOGGER\caddy-root.crt")).NotAfter`. Ara ve uç sertifikaları Caddy kendisi yeniler; kök sertifikanın yenilenmesi için bir yordam bu belgelerde yazılı değildir |
| Saklama süresi | Kurulumdan iki yıl (730 gün) sonra | Uyum Durumu kart 4 | Saklama varsayılan olarak kapalıdır; kasada `[retention] days`'ten eski günler birikince kart **Dikkat** gösterir. Saklamayı açmak ve süreyi (en az 730 gün) belirlemek sahibin kararıdır; hukuk müşavirinizle değerlendirin ([UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 2.4, bu belgenin 7. bölümü) |
| TimescaleDB kurulu bir veritabanında kilit tablosu | Yılda bir | Tablo sayısı ile `max_locks_per_transaction` | [YEDEKLEME.md](YEDEKLEME.md) bölüm 7 ve 8: tablo sayısı büyüdükçe gece yedeği `out of shared memory` ile başarısız olabilir |

## 6. Güncellemeler ve değişiklikten sonra

**ARCILOGGER sürümü.** ARCILOGGER güncelleme indirmez: yeni sürüm, yeni çevrimdışı paketle
[KURULUM.md](KURULUM.md) bölüm 13'teki adımlarla kurulur. Kurulu sürüm, yayın tarihi ve lisansın
bakım süresi **Sistem → Sürüm ve güncelleme** bloğundadır.

- Önce: paketin yayın tarihi lisansın bakım süresi içinde mi ([LISANS.md](LISANS.md) bölüm 7)?
  Bakım penceresi seçin: toplayıcı program dosyaları değiştirilirken durur ve bu sürede UDP ile
  gelen loglar kaybolur. Gece yedeği (01:40) sürerken başlatmayın ([KURULUM.md](KURULUM.md)
  bölüm 13).
- Sonra: Sistem sayfasında yeni sürümü ve hizmetleri, Uyum Durumu kartlarını denetleyin.
  Yükseltme öncesi yedekler (`D:\ARCILOGGER\backups\db`) kendiliğinden silinmez; eskilerini elle
  silin ([KURULUM.md](KURULUM.md) bölüm 13). Geri dönüş: aynı bölümdeki `-Rollback`.

**Windows güncellemeleri.** Güncellemeler kurulmalıdır; genel internet erişimi (Windows Update)
yalnızca bakım penceresinde açılır ([KURULUM.md](KURULUM.md) bölüm 0). Sıkı giden güvenlik
duvarı kipinde bakım sırasında `-StrictOutbound:$false` ile kapatın ([KURULUM.md](KURULUM.md)
bölüm 12). Yeniden başlatma sırasında gelen UDP syslog kaybolur: yeniden başlatmayı log
trafiğinin az olduğu bir saatte, elle yapın. Masaüstü Windows 11'deki ayarlar:
[KURULUM.md](KURULUM.md) bölüm 17.

**Yapılandırma değiştikten sonra.** `arcilogger.toml`, `secret.key` ya da Caddy CA klasörü
(`caddy\`) değiştiyse şifreli, çevrim dışı kopyayı yenileyin ve Uyum Durumu kart 10'da
**Yapılandırma yedeğini aldım** ile onaylayın ([YEDEKLEME.md](YEDEKLEME.md) bölüm 3). Hangi
değişikliğin hizmetlerin yeniden başlatılmasını istediği: [ILK-ADIMLAR.md](ILK-ADIMLAR.md)
bölüm 4, [AYARLAR.md](AYARLAR.md) bölüm 2.

## 7. Disk, saklama ve veritabanı penceresi

- **Disk dolu:** veri ya da sistem diski %80'i geçince (`alerts.disk_used_percent`) `R20-disk`
  açılır; Sistem sayfası diskin bu hızla ne zaman dolacağını tahmin eder. Disk dolarsa ham loglar
  yazılamaz (`R20-spool`). Yer açmak için ham kayıtları ve kasayı **silmeyin**; diski büyütün ya
  da başka dosyaları taşıyın ([UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 4.2).
- **Yedek için yer:** gece yedeği, boş alan `[backup] min_free_gb` (10 GB) ile en yeni yedeğin
  boyutunun toplamından azsa başlamaz; yedekler yaklaşık 30 yedek kadar yer tutar
  ([YEDEKLEME.md](YEDEKLEME.md) bölüm 2).
- **Ham kayıtlar ve kasa:** saklama kapalıyken hiçbir gün silinmez. Açıkken `Retention` görevi
  `[retention] days` (varsayılan 760, en az 730) günden eski günleri imha tutanağıyla siler;
  Ayarlar → Saklama silinecek gün sayısını önceden gösterir ve yazılı onay ister
  ([UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 2.4, [AYARLAR.md](AYARLAR.md) bölüm 1).
- **Veritabanı penceresi:** ayrıştırılmış kayıtlar veritabanında `db.retention_days` (30) gün
  kalır; daha eski bir gün gerektiğinde 5651 sorgusu ve Arama onu arşivden yeniden yükler. Mühürlü
  kasadaki ham kayıtlar bundan etkilenmez ([AYARLAR.md](AYARLAR.md) bölüm 1, "Veritabanı" grubu;
  [YEDEKLEME.md](YEDEKLEME.md) bölüm 1).
- **Tek diskli bir bilgisayar:** ham loglar, kasa, veritabanı ve yedekler Windows ile aynı
  diskte durur; replikayı açın ve yedekleri sunucu dışına kopyalayın ([KURULUM.md](KURULUM.md)
  bölüm 17).

## 8. Uyarılar: ne anlama gelir, nereye bakılır

Her uyarı **Güvenlik** sayfasında, ne yapılacağını adım adım söyleyen ayrıntısıyla görünür.
Kodların anlamı, önemi, eşikleri ve ne yapılacağı [UYARILAR.md](UYARILAR.md) bölüm 2'dedir;
güvenlik kuralları (R01–R19) bölüm 9'da, kısa tablo [ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 9'da,
yasal geçerlilik şeridi [ZAMAN-DAMGASI.md](ZAMAN-DAMGASI.md) bölüm 5'te. Bu tablo kodları alana
göre gruplar ve ilk bakılacak yeri söyler; anlamlarını oradan okuyun.

| Alan | Kodlar | İlk bakılacak yer |
|---|---|---|
| Log toplama ve kaynaklar | `R15`, `new-log-source`, `wrong-transport`, `R20-parse`, `R20-source-clock`, `R20-snmp`, `R20-spool`, `R20-spool-torn` | Kaynaklar sayfası; [DEVICE-SETUP.md](DEVICE-SETUP.md) bölüm 4; Uyum Durumu kart 1 |
| Mühürleme, doğrulama ve saat | `R20-seal`, `R20-seal-config`, `R20-seal-skip`, `R20-verify`, `R20-clock` | Mühürleme sayfası, `& $core status`, `D:\ARCILOGGER\logs\core.log`; [ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 3; Uyum Durumu kart 2, 3 ve 6 |
| Zaman damgası: kontör, sertifika, yeniden damgalama, SİL | `R20-credit`, `R20-renewal`, `R20-cert`, `R20-crl` | Uyum Durumu kart 5; [ZAMAN-DAMGASI.md](ZAMAN-DAMGASI.md) bölüm 3, 4 ve 6 |
| İkinci kopya ve yedek | `R20-replica`, `R20-backup` | Uyum Durumu kart 9 ve 10; [YEDEKLEME.md](YEDEKLEME.md) bölüm 2, 4.1 ve 7 |
| Saklama, veritabanı ve disk | `R20-retention`, `R20-db-window`, `R20-disk` | Uyum Durumu kart 4; Sistem sayfası; bu belgenin 7. bölümü |
| Kira kanıtı, internet çıkışları, içerik filtresi | `R20-lease`, `R20-nat`, `R20-filter` | Kaynaklar → Kira kanıtı; Uyum Durumu kart 7 ve 8; [UYARILAR.md](UYARILAR.md) bölüm 2 |
| Bildirimler | `R20-email`, `R20-webhook`, `R20-report` | [UYARILAR.md](UYARILAR.md) bölüm 4 ve 6; [KURULUM.md](KURULUM.md) bölüm 7.3; Raporlar sayfası ([ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 14) |
| Hizmetler ve tarayıcıdan yönetim | `R20-job`, `R20-rules`, `R20-admin`, `R20-config-change` | `D:\ARCILOGGER\logs\worker.log`; [AYARLAR.md](AYARLAR.md) bölüm 8; Değişiklik geçmişi sayfası |
| Lisans | `R20-license`, `R20-license-limit`, `R20-license-maintenance` | Ayarlar → Lisans; [LISANS.md](LISANS.md) bölüm 5 ve 6. 5651 işlevleri hiçbir lisans durumunda kapanmaz |
| Güvenlik kuralları | `R01`–`R14`, `R16`–`R19` | [UYARILAR.md](UYARILAR.md) bölüm 9; Ayarlar → Güvenlik kuralları |

Denetimlerin kendiliğinden çözemediği uyarıları (ör. `R20-spool`, saklama görevinin uyarıları)
inceledikten sonra nedeni not olarak ekleyip elle kapatın ([ILK-ADIMLAR.md](ILK-ADIMLAR.md)
bölüm 7, [UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 2.4).

## 9. Sunucu değişikliği

Yeni donanım, Windows'un yeniden kurulması ya da yeni bir sanal makine bir sunucu değişikliğidir.
ARCILOGGER'da bunun için tek bir komut yoktur; değişiklik, var olan parçalardan yapılır: yeni
sunucuya kurulum ([KURULUM.md](KURULUM.md)), çevrim dışı kopya ([YEDEKLEME.md](YEDEKLEME.md)
bölüm 3), veritabanının yeni bir veritabanına geri yüklenmesi ve felaket sonrası kurulum sırası
([YEDEKLEME.md](YEDEKLEME.md) bölüm 5), lisansın yeni sunucu için yeniden düzenlenmesi
([LISANS.md](LISANS.md) bölüm 9). **Bu yordamın bütünü sahada denenmedi**; felaket sonrası
kurulum sırası da "sahada doğrulanacak" olarak işaretlidir ([YEDEKLEME.md](YEDEKLEME.md) bölüm 8).
İlk değişikliği önce bir deneme sunucusunda yapın, sonucu ve süreleri yazın; eski sunucuyu yeni
sunucu kabul edilene kadar kapatmayın ve silmeyin.

### 9.1 Önceden

1. **Lisans.** Lisans sunucu kimliğine bağlıdır: yeni bir sunucu, Windows'un yeniden kurulması ya
   da anakart değişikliği yeni bir sunucu kimliği verir. Yeni sunucuda durum `wrong_server` olur,
   ücretli modüller kapanır, 5651 işlevleri çalışır; ek süre yoktur ([LISANS.md](LISANS.md)
   bölüm 9 ve 5). Değişikliği lisans verenle önceden planlayın; yeni sunucunun istek kodunu
   kurulumdan hemen sonra gönderin (bölüm 9.3).
2. **Çevrim dışı kopya güncel mi?** `arcilogger.toml`, `secret.key`, Caddy CA klasörü (`caddy\`)
   ve isteğe bağlı `secrets.json` ([YEDEKLEME.md](YEDEKLEME.md) bölüm 3); Kamu SM kullanılıyorsa
   `kamusm-roots` klasörü de ([YEDEKLEME.md](YEDEKLEME.md) bölüm 1, tablo). `secret.key`
   olmadan her kullanıcının iki adımlı doğrulamayı yeniden kurması ve kimlik bilgilerinin yeniden
   girilmesi gerekir ([ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 10).
3. **Replika güncel mi?** Felaket sonrası kurulum sırası kasayı replikadan geri getirir; Uyum
   Durumu kart 9 son günlerin kopyalanıp doğrulandığını göstermelidir
   ([UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 2.9). Replika yalnızca mühürlü gün klasörlerini
   (`vault\YYYY\MM\DD`) kopyalar; yenileme kayıtları (`vault\renewals`) ve imha tutanakları
   (`vault\deletions`) replikada yoktur. Eski sunucu çalışıyorsa bunları oradan alın (bölüm 9.2).
4. **Zaman damgası.** Kamu SM kullanılıyorsa yeni sunucuya Java 8 ve Zamane istemcisi gerekir
   ([KURULUM.md](KURULUM.md) bölüm 3 ve 5). Kimlik bilgileri `secrets.json` ile taşınmazsa yeni
   sunucuda yeniden girilir ([YEDEKLEME.md](YEDEKLEME.md) bölüm 3).
5. **Adres.** Yeni sunucu eskisinin IP adresini alırsa cihazlarda bir şey değişmez. Almazsa
   cihazların syslog hedefini yeni adrese çevirmek gerekir ([DEVICE-SETUP.md](DEVICE-SETUP.md)
   bölüm 2.1 ve 3). Kurulum programı yeni sunucuda yönetici PC'sinin adresini de ister
   ([KURULUM.md](KURULUM.md) bölüm 7.1).
6. **Geçiş anı.** Eski sunucuda son gün mühürlenip replikaya kopyalandıktan sonra (Seal 00:10'dan
   sonra, Replica saatte bir) son bir veritabanı yedeği alın (`& $db backup run`), sunucu dışına
   kopyalayıp SHA-256'sını kaydedin ([YEDEKLEME.md](YEDEKLEME.md) bölüm 4). Bu andan sonra eski
   sunucuya gelen loglar yalnızca orada kalır: bu belgelerde iki sunucunun aynı güne ait ham
   kayıtlarını birleştiren bir yol yoktur. Cihazları yeni sunucuya bu yüzden olabildiğince çabuk
   çevirin.

### 9.2 Yeni sunucuda

Sıra [YEDEKLEME.md](YEDEKLEME.md) bölüm 5'teki felaket sonrası kurulum sırasıdır; buradaki notlar
ona eklenir.

1. Windows'u, veri diskini, ağı ve saati hazırlayın; önkoşulları kurun ([KURULUM.md](KURULUM.md)
   bölüm 0–3).
2. Çevrim dışı ortamdan `arcilogger.toml`, `secret.key` (ve varsa `secrets.json`) dosyalarını ve
   `caddy\` klasörünü `C:\ProgramData\ARCILOGGER\` içine kopyalayın; Kamu SM için `kamusm-roots`
   klasörünü de. Kurulum programını çalıştırmadan önce kopyaladığınız `arcilogger.toml`
   dosyasında iki değeri denetleyin:
   - `data_dir`: yeni sunucudaki veri klasörü olmalıdır. Kurulum programı bir yapılandırma
     varken veri klasörünü `data_dir`'den alır, ondan farklı bir `-DataRoot`'u reddeder ve
     seçtiği klasörü `C:\ProgramData\ARCILOGGER\data-root.txt` kaydına yazar; hizmetler ve
     görevler bu kayıttan farklı bir `data_dir`'i reddeder ([KURULUM.md](KURULUM.md) bölüm 7.2,
     "Veri klasörü kaydı"; [AYARLAR.md](AYARLAR.md) bölüm 5). `data-root.txt`'yi eski sunucudan
     kopyalamayın.
   - `[collector] bind`: yeni sunucunun adresi olmalıdır (toplayıcı bu adreste dinler).
3. Kasayı `D:\ARCILOGGER\vault` klasörüne geri getirin: eski sunucu çalışıyorsa bütün `vault`
   klasörünü (yenileme kayıtları ve imha tutanaklarıyla), değilse replikadaki gün klasörlerini.
   Eski sunucu çalışıyorsa mühürleme durumlarını (`D:\ARCILOGGER\state\seal`) ve saklanan iptal
   listelerini (`D:\ARCILOGGER\state\crl`) de aynı yerlere kopyalayın. Mühürleme bir günü
   mühürlenmiş saymak için kasadaki manifestin yanında `state\seal` içindeki durum dosyasına
   bakar. Bu dosyalar olmadan kasadaki her günü bir sonraki çalışmasında yeniden ele alır: damgası
   doğrulanan günü yeni damga almadan tamamlar, doğrulanamayan bir damgayı ise siler ve günü
   yeniden mühürlemeye çalışır. Seal görevi kurulumdan birkaç dakika sonra çalışır; bu yüzden
   `state\seal` ve kök sertifikalar (Kamu SM'de `kamusm-roots`; pilot döneminde test damgalı
   günler varsa onların kökü de, [ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 3) kurulumdan **önce**
   yerinde olmalıdır. Mühürlü dosyalar mühürlenirken salt okunur yapılır
   ([ADR-0003](adr/0003-integrity-on-windows.md)); kopyaların yeni sunucudaki izinleri denenmedi
   (bölüm 9.4).
4. Kurulum programını çalıştırın ([KURULUM.md](KURULUM.md) bölüm 7). Kurulum, var olan anahtarı
   ve yapılandırmayı korur ([YEDEKLEME.md](YEDEKLEME.md) bölüm 5).
5. Eski sunucunun son veritabanı yedeğini yeni bir veritabanına geri yükleyip ARCILOGGER'ı ona
   geçirin ([YEDEKLEME.md](YEDEKLEME.md) bölüm 5, adım 1–3). Kullanıcılar, roller, 5651
   sorguları, kişiler ve denetim kaydı yalnızca veritabanında ve yedeklerinde vardır
   ([YEDEKLEME.md](YEDEKLEME.md) bölüm 1).

### 9.3 Geçişten sonra

1. **Lisans:** yeni sunucunun istek kodunu alın (Ayarlar → Lisans → **Etkinleştirme** ya da
   `& $db license request-code --config $cfg`), lisans verene gönderin ve gelen `.lic` dosyasını
   yükleyin ([LISANS.md](LISANS.md) bölüm 4). Eski sunucunun lisansı sonraki bir sürümde iptal
   edilir ([LISANS.md](LISANS.md) bölüm 9).
2. **Zincir:** `& $core verify --all --deep` (aylık doğrulamanın komutu) bütün zinciri ham
   veriyle doğrulamalıdır; `& $core status` çıktısında `pending_days` ve `last_sealed_day`
   değerlerine bakın ([ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 9).
3. **Uyum Durumu:** on kartın hepsi; özellikle kart 3 (zincir), kart 9 (replika) ve kart 10
   (yedekler) ([UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 2).
4. **Cihazlar:** her kaynak Kaynaklar sayfasında "Etkin" görünmelidir; bir cihazın ilk denemesi
   [DEVICE-SETUP.md](DEVICE-SETUP.md) bölüm 4'tedir.
5. **Yönetici PC'leri:** kurulumun sonunda yazılan kök sertifika parmak izi eskisiyle aynıysa
   yönetici PC'lerinde bir şey değişmez; değilse kök sertifikayı yeniden kurun
   ([KURULUM.md](KURULUM.md) bölüm 8).
6. **Deneme sorgusu:** eski bir gün için bir 5651 sorgusu ([ILK-ADIMLAR.md](ILK-ADIMLAR.md)
   bölüm 8); veritabanı penceresinden eski günler arşivden yeniden yüklenir.
7. **Çevrim dışı kopya:** yeni sunucunun `arcilogger.toml` dosyası değiştiyse yeni bir kopya alıp
   kart 10'da onaylayın ([YEDEKLEME.md](YEDEKLEME.md) bölüm 3).
8. **Eski sunucu:** yeni sunucu kabul edilene kadar dokunmayın. Kayıtlarıyla birlikte kaldırmak
   ([KURULUM.md](KURULUM.md) bölüm 14.1) sahibin kararıdır; saklama yükümlülüğü yönünden hukuk
   müşavirinizle değerlendirin.

### 9.4 Sahada denenmemiş olanlar

- Bu bölümün sırası bütünüyle; felaket sonrası kurulum sırası ([YEDEKLEME.md](YEDEKLEME.md)
  bölüm 8).
- Kasanın ve `state\seal` klasörünün eski sunucudan kopyalanması, kopyalanan dosyaların izinleri;
  mühürleme durumları olmadan geri getirilen bir kasada Seal görevinin ilk çalışması.
- Replika görevinin yeni sunucudaki ilk çalışması (kopyalama durumları `state\replica` içindedir).
- Kurulum programının kopyalanan Caddy CA klasörünü koruyup korumadığı (kök sertifika parmak izi
  karşılaştırması, bölüm 9.3).
- Geçiş anından sonra eski sunucuya gelen logların durumu (bölüm 9.1, adım 6).

## 10. Windows 11 bilgisayardan Windows Server'a

ARCILOGGER, ARCILOGGER'a ayrılmış bir Windows 11 Pro bilgisayarda da çalışır; aynı paket ve aynı
kurulum programı Windows Server'a da kurulur ([KURULUM.md](KURULUM.md) bölüm 0 ve 17). Windows 11
bilgisayardan Windows Server'a geçiş, bölüm 9'daki sunucu değişikliğidir: yeni bir sunucu
kimliği, dolayısıyla `wrong_server` ve yeni bir lisans dosyası. **Bu geçiş sahada denenmedi**;
bölüm 9.4'teki her şey burada da geçerlidir. Farklar:

1. **Veri klasörü.** `D:` sürücüsü olmayan bir Windows 11 bilgisayarda veri klasörü
   `C:\ARCILOGGER`'dır ([KURULUM.md](KURULUM.md) bölüm 17, "Tek disk"); Windows Server'da önerilen
   ayrı bir veri diski `D:`'dir ([KURULUM.md](KURULUM.md) bölüm 0 ve 1.1). Kopyaladığınız
   `arcilogger.toml` dosyasında `data_dir` değerini yeni klasöre çevirin (örneğin
   `data_dir = "D:/ARCILOGGER"`) ve kasayı ve `state\seal` klasörünü bu klasörün altına, aynı alt
   klasörlere kopyalayın (bölüm 9.2, adım 2 ve 3). `data-root.txt`'yi kopyalamayın.
2. **Virüs koruması.** Windows Server'da Defender'ın gerçek zamanlı taraması açıktır; kurulumun
   anlattığı istisnaları yeni sunucuda da verin ([KURULUM.md](KURULUM.md) bölüm 2, adım 5).
3. **Eski bilgisayar.** Masaüstü Windows'ta kurulum uyku ve hazırda bekletme ayarlarını değiştirip
   öncekileri saklar; kaldırma onları geri yükler ([KURULUM.md](KURULUM.md) bölüm 17 ve 14).
   Bilgisayarı başka bir işe vermeden önce bölüm 9.3'teki 8. adıma bakın.
4. **BitLocker.** Windows 11'de cihaz şifrelemesi açıksa anakart, TPM ya da BIOS değişikliğinden
   sonra disk kurtarma anahtarı olmadan açılmaz ([KURULUM.md](KURULUM.md) bölüm 17): eski
   bilgisayarın diskinden bir şey alacaksanız kurtarma anahtarını geçiş bitene kadar elinizin
   altında tutun.

## 11. Sahada doğrulanacaklar

- Sunucu değişikliği ve Windows 11'den Windows Server'a geçiş: bölüm 9.4 ve 10.
- Yedek ve geri yükleme: [YEDEKLEME.md](YEDEKLEME.md) bölüm 8.
- Uyum Durumu ve Sistem sayfası: [UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 6.
- Kurulum: [KURULUM.md](KURULUM.md) bölüm 16.
- Zaman damgası sağlayıcıları: [ZAMAN-DAMGASI.md](ZAMAN-DAMGASI.md) bölüm 8.
