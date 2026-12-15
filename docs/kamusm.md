# Kamu SM zaman damgası / Kamu SM time stamping

> Bilinen gerçekler Kamu SM'nin kendi sayfalarından alınmıştır (12.10.2026). "Açık" olarak
> işaretli konular Kamu SM **test sunucusunda** netleştirilecek ve bu belge güncellenecektir.
> English: [below](#english).

## 1. Bilinen gerçekler

| Konu | Bilgi | Kaynak |
|---|---|---|
| Üretim sunucusu | `http://zd.kamusm.gov.tr`, port 80 (düz HTTP) | Kamu SM SSS |
| Test sunucusu | `http://tzd.kamusm.gov.tr`, port 80 — **yasal geçerliliği yok** | Kamu SM istemci sayfası |
| Güvenlik duvarı | Yalnızca `Content-Type: application/timestamp-query` kabul edilir; diğer istekler bağlantı sıfırlamasıyla düşer (tarayıcı/curl testleri çalışmaz) | Kamu SM SSS |
| Protokol | RFC 3161 uyumlu (CWA 14167-1, ETSI TS 101 861); yalnızca verinin özeti gönderilir | Kamu SM SSS |
| Kimlik doğrulama | Müşteri no + parola; standart dışı `identity` HTTP başlığı (yalnızca topluluk araçlarında tarif edilmiş) | kamusm-go (lisanssız, yalnızca davranış incelendi) |
| Resmî istemci | "Zamane" konsol istemcisi `tss-client-console-3.1.33.jar`, **Java 1.8** gerekir; `License_62_GENEL_ZD_ISTEMCI.zip` ile birlikte, SHA-256 değerleri sayfada yayımlanır | Kamu SM "Ücretsiz Zaman Damgası İstemci Yazılımı" |
| Kontör | Normal zaman damgası 1 kontör; en az 10.000 kontör satın alınır; kontörün süresi dolmaz | Kamu SM başvuru sayfası |
| Satın alma | `zdportal.kamusm.gov.tr` → "kurumsal" başvuru → sipariş → ödeme → kontör yüklenir | Kamu SM başvuru sayfası |
| Kök sertifikalar / SİL | `sertifikalar.kamusm.gov.tr` | Kamu SM |
| İletişim | 444 5 576, bilgi@kamusm.gov.tr | Kamu SM |

Konsol istemcisi komutları (Kamu SM sayfasındaki kullanım):

```text
java -jar tss-client-console-3.1.33.jar -z  <dosya> <sunucu> <port> <müşteri no> <parola> [proxy ip] [proxy port] [proxy kullanıcı] [proxy parola] [sha-256]
java -jar tss-client-console-3.1.33.jar -ZC <...aynı...>        # damga al + sunucu sertifika imzasını kontrol et
java -jar tss-client-console-3.1.33.jar -c  <dosya> <dosya>.zd   # damgayı kontrol et
java -jar tss-client-console-3.1.33.jar -CC <dosya> <dosya>.zd   # + sunucu sertifikası kontrolü
java -jar tss-client-console-3.1.33.jar -k  <sunucu> <port> <müşteri no> <parola>   # kontör sorgula
```

## 2. ARCILOGGER bunu nasıl kullanır?

- Her gün **bir** zaman damgası: günlük manifest (`manifest-YYYY-MM-DD.json`) damgalanır →
  yılda 365 kontör; 10.000 kontör yaklaşık 27 yıl yeter. Saklama/imha açıksa kasa saklama
  süresini geçtikten sonra imha tutanakları da damgalanır: toplu imha ile (`retention.batch_days`,
  varsayılan 30) yılda yaklaşık 12 damga daha, yani yaklaşık 377 kontör; 10.000 kontör yaklaşık
  26 yıl.
- Sağlayıcılar (`[tsa] provider`):
  - `zamane` — resmî konsol istemcisi; bu sürümde Kamu SM üretim sunucusundan
    (`zd.kamusm.gov.tr`) damga almanın **desteklenen tek yolu**. ARCILOGGER bir Kamu SM damgasını yalnızca
    Kamu SM üretim sunucusundan alınmışsa **ve** doğrulanan sertifika zinciri
    `[tsa] legal_root_fingerprints` listesindeki bir köke ulaşıyorsa yasal nitelikli
    (`legal_grade`) gösterir; test sunucusunun damgalarının yasal geçerliliği yoktur (Kamu SM).
    Damgaların hukuki değerlendirmesi için hukuk müşavirine danışın.
  - `turktrust` — TÜRKTRUST'ın zaman damgası hizmeti (RFC 3161, kullanıcı adı ve parolayla,
    `https://`); örnek ayar dosyası `arcilogger.example.toml` bu sağlayıcıyla gelir. Kamu SM'ye
    bağlanmaz; ayrıntılar ve damgalarının yasal niteliği: [turktrust.md](turktrust.md).
  - `rfc3161` — genel RFC 3161 istemcisi; `identity` başlığı göndermez, Kamu SM'de çalışmaz;
    yalnızca geliştirme.
  - `mock` — test/demo; kendi test sertifika otoritesi; **asla yasal değildir**. Köküne yalnızca
    `provider = "mock"` iken güvenilir: üretim sunucusunda kullanılmaz (bölüm 4 adım 1).
  - `native` (Kamu SM'ye doğrudan, `identity` başlığıyla) — henüz yok; test hesabıyla Zamane
    sonuçlarıyla karşılaştırılarak geliştirilecek ve bayrak arkasında kalacak.
- Zamane istemcisinin ekran mesajları ve çıkış kodları belgelenmemiştir. ARCILOGGER bunlara
  güvenmez: bir damga, ancak `.zd` dosyası oluşmuşsa, ayrıştırılabiliyorsa **ve kendi bağımsız
  doğrulayıcımızdan geçerse** kabul edilir (CMS imzası, ESSCertID/ESSCertIDv2, `id-kp-timeStamping`
  EKU, sabitlenmiş Kamu SM köklerine kadar zincir, dosya özeti).
- Müşteri no ve parola şifreli saklanır (`arcilogger-core secret set kamusm.customer` /
  `kamusm.password`); hiçbir log ve çıktıda görünmez (istemci çıktısında `***` ile maskelenir).
- **Kalan risk:** Zamane parolayı komut satırında alır. Windows'ta yalnızca yöneticiler başka bir
  hesabın işlem komut satırını okuyabilir. Görev, Windows'un paylaşılan LOCAL SERVICE hesabıyla
  çalışır: aynı hesapla çalışan başka bir Windows hizmeti bu komut satırını görebilir (ve
  `secret.key` ile gizli depoyu da açabilir). Görevlere ayrı bir kimlik verilmesi açık bir sahip
  kararıdır ([ADR-0007](adr/0007-windows-installer.md) bölüm 8).

## 3. Açık konular (test sunucusunda netleşecek)

| # | Soru | Neden önemli | Durum |
|---|---|---|---|
| K1 | `.zd` dosyası `TimeStampResp` mı, yalnızca `TimeStampToken` mı? | Doğrulayıcı ikisini de kabul ediyor; denetçi kılavuzundaki `openssl` komutu buna göre değişir | Açık |
| K2 | Hangi özet algoritmaları kabul ediliyor (SHA-256 kesin, SHA-512?) | `tsa.digest` ayarı | Açık |
| K3 | Hata metinleri: yanlış parola, kontör yok ("Not enough credit"), hatalı istek | Hata sınıflandırması (`zamane.py`) | Açık — şimdilik anahtar kelimeyle |
| K4 | Kontör sorgusunun çıktı biçimi | `tsa.credit_regex` (varsayılan: "kontör/credit" kelimesinden sonraki ilk sayı); yanlışsa test **yüksek sesle** başarısız olur | Açık |
| K5 | `certReq` dikkate alınıyor mu (TSA sertifikası belirtece ekleniyor mu)? | Sertifika yoksa doğrulama için ayrıca indirilmesi gerekir | Açık |
| K6 | TSA sertifikasının EKU uzantısı kritik mi? | RFC 3161 kritik olmasını ister (varsayılan: değilse hata). Kamu SM profili kritik değilse `tsa.require_critical_eku = false`: seçim her manifeste (`tsa.require_critical_eku`) mühürlenir, doğrulayıcılar o günler için uyarı verir | Açık |
| K7 | İzin verilen istek sıklığı / hız sınırı | Yeniden deneme planı | Açık |
| K8 | `identity` başlığının tam ASN.1 yapısı; PBKDF2 tuzu IV ile aynı mı? | `native` sağlayıcı | Açık |
| K9 | Çıkış kodları ve konsol çıktısı dili/kod sayfası (cp1254?) | Günlükler | Açık |
| K10 | Kök ve ara sertifikaların indirileceği kesin adresler, SİL adresleri | `tsa.roots_dir`; SİL indirme ve kontrolü (`[tsa] crl_urls`, boşsa sertifikalardaki dağıtım noktaları; programda yazılı adres yoktur — [ZAMAN-DAMGASI.md](ZAMAN-DAMGASI.md) bölüm 4) | Açık |

## 4. Bağlantı testi (kurulumda)

Web arayüzünde **Ayarlar → Zaman damgası** sihirbazı 2–7. adımları aynı sırayla yapar: Java seçimi,
Zamane istemcisinin yüklenmesi (bilinen bir sürüm değilse SHA-256 karşılaştırması ve konsolda
`approve-jar`), kök sertifikalar ve yasal parmak izleri, müşteri bilgileri (kaydederken kontör
sorgusuyla denenir), test sunucusunda damga testi, üretime geçiş ([AYARLAR.md](AYARLAR.md)
bölüm 4). Bu sürüm hiçbir Zamane sürümünü tanımaz: tarayıcıdan yüklenen istemci her zaman
konsolda `approve-jar` bekler, en erken `jar_hold_hours` (varsayılan 24) sonra. Bu arada öteki
adımlar (kökler, müşteri bilgileri, eşik) kaydedilebilir; müşteri bilgileri istemci
etkinleşmeden kontör sorgusuyla denenemez ("Kontör sorgusu yapılmadı" uyarısı), bunu istemci
onaylanınca "Kontör sorgula" ile yapın. Beklememek için istemciyi kurulumda `-ZamaneJar` ile
kurun ([KURULUM.md](KURULUM.md) bölüm 7). Aşağıdaki adımlar konsoldaki yoldur.

1. Test kullanıcısı isteyin (aşağıdaki e-posta). Kullanıcı gelene kadar ne olacağına ilk başarılı
   mühürden **önce** karar verin ([ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 3): zinciri canlıya geçiş
   gününde başlatmak (`[seal] first_day`) ya da test süresinde de mühürlemek; seçim sahibindir.
   Test süresinde mühürlenen günler kalıcı olarak test damgalı kalır (gün bitiminden 48 saatten
   sonra damgalananlar ayrıca kalıcı olarak "geç damgalandı"); doğrulanabilmeleri için test
   damgalarının bağlandığı kök, o günler var olduğu sürece `kamusm-roots` klasöründe kalmalıdır
   (K10, sahada doğrulayın). **Sunucuda `provider = "mock"` kullanmayın:** mock'un köküne yalnızca
   `provider = "mock"` iken güvenilir; sağlayıcı Kamu SM'ye çevrilince mock damgalı günler
   doğrulanamaz (`R20-verify`). Bir deneme sunucusunda mock kullanıldıysa deneme verisini üretime
   taşımayın ve gerçek sağlayıcıya geçtikten sonra `state\mock-tsa` klasörünü (mock'un özel
   anahtarları) silin.
2. Zamane ZIP'ini Kamu SM sayfasından indirin, sayfadaki SHA-256 ile karşılaştırın, jar dosyasını
   `C:\ProgramData\ARCILOGGER\zamane\` altına koyun. Java 8 (Eclipse Temurin 8 JRE) kurun.
3. Kamu SM kök sertifikalarını `sertifikalar.kamusm.gov.tr` adresinden indirin,
   `C:\ProgramData\ARCILOGGER\kamusm-roots\` altına koyun; SHA-256 parmak izlerini Kamu SM'nin
   yayımladığı değerlerle karşılaştırın ve kayda geçirin. Karşılaştırdığınız parmak izlerini
   `tsa.legal_root_fingerprints` listesine yazın: ARCILOGGER bir günü (rapor, mühür takvimi, kanıt
   paketi) ancak damga zinciri bu köklerden birine ulaşıyorsa "yasal sınıf" gösterir; liste boşken
   hiçbir gün öyle gösterilmez. Bu durumda Kamu SM üretim damgalı günler test damgası olarak da
   gösterilmez: rapor, mühürleme sayfası ve kanıt paketi "Kamu SM üretim damgası olarak beyan
   edilmiş; kök parmak izi tanımlı değil" der ve karşılaştırılacak parmak izini verir.
   `tsa-test` çıktısındaki `root_sha256` damganın bağlandığı kökü gösterir.
   **Bu adım `tsa-test`'ten önce gelir:**
   `tsa-test` önce damgayı alır (1 kontör), sonra onu bu köklerle doğrular; kökler yoksa kontör
   harcanmış olarak "no pinned root certificates" hatasıyla biter. Gece mühürlemesi de kökler
   olmadan çalışmaz.
4. Kimlik bilgilerini kaydedin (gizli depo anahtarını kurulum programı `secret init` ile
   oluşturur): `secret set kamusm.customer`, `secret set kamusm.password`. Komutlar yönetici
   PowerShell'inde tam yoluyla çalışır:
   `& "C:\Program Files\ARCILOGGER\venv\Scripts\arcilogger-core.exe" secret set kamusm.customer`.
   Sonra `& "C:\Program Files\ARCILOGGER\scripts\Set-ArciVaultAcl.ps1"`: konsoldan her
   `secret set` `secrets.json` dosyasını yeniler ve yönetim hizmetinin (ArciAdmin) yazma hakkını
   düşürür ([AYARLAR.md](AYARLAR.md) bölüm 7). Web arayüzündeki Kamu SM sihirbazıyla kaydedilen
   değerlerde bu gerekmez.
5. `arcilogger-core.exe credit` → kontör okunuyor mu? (K4)
6. `arcilogger-core.exe tsa-test` → 1 KB rastgele dosya damgalanır ve doğrulanır; çıktı genTime,
   seri no, TSA adı ve sertifika geçerliliğini gösterir. Oluşan `.zd` dosyası K1/K5/K6
   sorularının cevabıdır; regresyon testleri için örnek olarak saklanır.
7. Başarılıysa üretime geçin ([KURULUM.md](KURULUM.md) bölüm 10, "Üretime geçiş"): kontör satın
   alma, üretim hesabının müşteri no ve parolasını `secret set` ile yeniden kaydetme (test
   bilgilerinin üretimde geçerli olup olmadığı doğrulanmadı), `[tsa]` içinde
   `url = "http://zd.kamusm.gov.tr"` ve Kamu SM kökünün SHA-256 parmak izini
   `legal_root_fingerprints` listesine yazma (liste boşsa hiçbir damga yasal nitelikli
   gösterilmez). API değişen yapılandırmayı birkaç saniye içinde kendisi yükler; kırmızı "test
   damgası" uyarısı yeniden başlatma olmadan kalkar.

### Test kullanıcısı talep e-postası (taslak)

```text
Kime: bilgi@kamusm.gov.tr
Konu: Zamane test kullanıcı talebi

Merhaba,

Kurum içi log kayıtlarımızı günlük olarak zaman damgasıyla mühürlemek için Zamane konsol
istemcisini test etmek istiyoruz. Test sunucusu (tzd.kamusm.gov.tr) için test kullanıcısı
talep ediyoruz.

Firma adı        : <...>
Vergi no         : <...>
Adres            : <...>
Sabit telefon    : <...>
İrtibat kişisi   : <...>
Cep telefonu     : <...>
İrtibat e-posta  : <...>

Saygılarımızla,
<ad soyad>
```

## 5. Bağımsız doğrulama (denetçi için)

```bash
# .zd bir TimeStampResp ise:
openssl ts -verify -in manifest-2026-10-12.json.zd -data manifest-2026-10-12.json -CAfile kamusm-kok.pem
# yalnızca TimeStampToken ise:
openssl ts -verify -token_in -in manifest-2026-10-12.json.zd -data manifest-2026-10-12.json -CAfile kamusm-kok.pem
# Kamu SM'nin kendi kontrolü:
java -jar tss-client-console-3.1.33.jar -CC manifest-2026-10-12.json manifest-2026-10-12.json.zd
```

ARCILOGGER'ın test belirteçleri `openssl ts -verify` ile otomatik testlerde de doğrulanır.

## 6. Uzun süreli geçerlilik

Zaman damgası, TSA sertifikası geçerli olduğu sürece geçerlidir. Her gün durum kaydına
`tsa_cert_not_after` yazılır. `Renew` görevi, sertifikanın bitimine `[tsa] renew_before_days`
(varsayılan 180) gün kala etkilenen damgaların özetlerini bir yenileme kaydında yeni bir damgayla
mühürler ([ZAMAN-DAMGASI.md](ZAMAN-DAMGASI.md) bölüm 3). Uyum Durumu sayfasının 5. kartı son
damganın TSA sertifikasının bitiş tarihini ve kalan gününü gösterir; 180 gün kala **Dikkat**, süre
dolduysa **Sorun** olur ([UYUM-DURUMU.md](UYUM-DURUMU.md) bölüm 2.5).

---

## English

> The known facts are taken from Kamu SM's own pages (12 October 2026). Topics marked "Açık"
> (Open) will be settled on Kamu SM's **test server**, and this document will be updated.

### 1. Known facts

| Topic | Information | Source |
|---|---|---|
| Production server | `http://zd.kamusm.gov.tr`, port 80 (plain HTTP) | Kamu SM FAQ |
| Test server | `http://tzd.kamusm.gov.tr`, port 80 — **no legal validity** | Kamu SM client page |
| Firewall | Only `Content-Type: application/timestamp-query` is accepted; other requests are dropped with a connection reset (browser/curl tests do not work) | Kamu SM FAQ |
| Protocol | Conforms to RFC 3161 (CWA 14167-1, ETSI TS 101 861); only the hash of the data is sent | Kamu SM FAQ |
| Authentication | Customer number + password; a non-standard `identity` HTTP header (described only in community tools) | kamusm-go (no licence; only its behaviour was studied) |
| Official client | The "Zamane" console client `tss-client-console-3.1.33.jar`, needs **Java 1.8**; comes with `License_62_GENEL_ZD_ISTEMCI.zip`, and the SHA-256 values are published on the page | Kamu SM "Ücretsiz Zaman Damgası İstemci Yazılımı" (free time-stamp client software) |
| Credit (kontör) | A normal time stamp costs 1 credit; at least 10,000 credits are bought; credits do not expire | Kamu SM application page |
| Purchase | `zdportal.kamusm.gov.tr` → "kurumsal" (corporate) application → order → payment → the credits are loaded | Kamu SM application page |
| Root certificates / CRLs (SİL) | `sertifikalar.kamusm.gov.tr` | Kamu SM |
| Contact | 444 5 576, bilgi@kamusm.gov.tr | Kamu SM |

Commands of the console client (the usage given on Kamu SM's page):

```text
java -jar tss-client-console-3.1.33.jar -z  <dosya> <sunucu> <port> <müşteri no> <parola> [proxy ip] [proxy port] [proxy kullanıcı] [proxy parola] [sha-256]
java -jar tss-client-console-3.1.33.jar -ZC <...aynı...>        # damga al + sunucu sertifika imzasını kontrol et
java -jar tss-client-console-3.1.33.jar -c  <dosya> <dosya>.zd   # damgayı kontrol et
java -jar tss-client-console-3.1.33.jar -CC <dosya> <dosya>.zd   # + sunucu sertifikası kontrolü
java -jar tss-client-console-3.1.33.jar -k  <sunucu> <port> <müşteri no> <parola>   # kontör sorgula
```

The placeholders and comments are in Turkish, as on the page: `<dosya>` is the file, `<sunucu>` the
server, `<müşteri no>` the customer number, `<parola>` the password, `[proxy kullanıcı]` and
`[proxy parola]` the proxy user and password, and `<...aynı...>` means the same arguments. The
comments: `-ZC` takes a stamp and checks the server certificate's signature; `-c` checks the stamp;
`-CC` also checks the server certificate; `-k` queries the credit.

### 2. How does ARCILOGGER use it?

- **One** time stamp a day: the daily manifest (`manifest-YYYY-MM-DD.json`) is stamped → 365
  credits a year; 10,000 credits last about 27 years. If retention/deletion is on, the deletion
  records are stamped as well once the vault passes the retention period: with batched deletion
  (`retention.batch_days`, default 30) about 12 more stamps a year, i.e. about 377 credits; 10,000
  credits last about 26 years.
- Providers (`[tsa] provider`):
  - `zamane` — the official console client; in this release the **only supported way** to get
    stamps from Kamu SM's production server (`zd.kamusm.gov.tr`). ARCILOGGER shows a Kamu SM stamp as
    legal grade (`legal_grade`) only if it was taken from Kamu SM's production server **and** the
    verified certificate chain reaches a root in the `[tsa] legal_root_fingerprints` list; the
    test server's stamps have no legal validity (Kamu SM). Ask your legal counsel for the legal
    assessment of the stamps.
  - `turktrust` — TÜRKTRUST's time-stamping service (RFC 3161, with a user name and password,
    `https://`); the example configuration `arcilogger.example.toml` comes with this provider. It
    does not connect to Kamu SM; details and the legal standing of its stamps:
    [turktrust.md](turktrust.md).
  - `rfc3161` — a generic RFC 3161 client; it sends no `identity` header and does not work with
    Kamu SM; development only.
  - `mock` — test/demo; its own test certificate authority; **never legal**. Its root is trusted
    only while `provider = "mock"`: it is not used on the production server (section 4, step 1).
  - `native` (directly to Kamu SM, with the `identity` header) — does not exist yet; it will be
    developed by comparing it with the Zamane results on a test account, and will stay behind a
    flag.
- The Zamane client's screen messages and exit codes are not documented. ARCILOGGER does not rely
  on them: a stamp is accepted only if the `.zd` file was created, can be parsed **and passes our
  own independent verifier** (CMS signature, ESSCertID/ESSCertIDv2, the `id-kp-timeStamping` EKU,
  a chain up to the pinned Kamu SM roots, the file hash).
- The customer number and the password are stored encrypted (`arcilogger-core secret set
  kamusm.customer` / `kamusm.password`); they appear in no log and no output (masked as `***` in
  the client output).
- **Remaining risk:** Zamane takes the password on its command line. On Windows only
  administrators can read another account's process command line. The task runs as Windows'
  shared LOCAL SERVICE account: another Windows service running as the same account can see this
  command line (and can also open the secret store with `secret.key`). Giving the tasks an identity
  of their own is an open owner decision ([ADR-0007](adr/0007-windows-installer.md) section 8).

### 3. Open questions (to be settled on the test server)

| # | Question | Why it matters | State |
|---|---|---|---|
| K1 | Is the `.zd` file a `TimeStampResp`, or only a `TimeStampToken`? | The verifier accepts both; the `openssl` command in the auditor guide depends on it | Open |
| K2 | Which hash algorithms are accepted (SHA-256 for certain, SHA-512?) | The `tsa.digest` setting | Open |
| K3 | Error texts: wrong password, no credit ("Not enough credit"), a bad request | Error classification (`zamane.py`) | Open — by keyword for now |
| K4 | The output format of the credit query | `tsa.credit_regex` (default: the first number after the word "kontör/credit"); if it is wrong, the test fails **loudly** | Open |
| K5 | Is `certReq` honoured (is the TSA certificate added to the token)? | Without the certificate it has to be downloaded separately for the verification | Open |
| K6 | Is the EKU extension of the TSA certificate critical? | RFC 3161 requires it to be critical (default: an error if it is not). If Kamu SM's profile is not critical, `tsa.require_critical_eku = false`: the choice is sealed into every manifest (`tsa.require_critical_eku`), and the verifiers warn for those days | Open |
| K7 | Allowed request frequency / rate limit | The retry plan | Open |
| K8 | The exact ASN.1 structure of the `identity` header; is the PBKDF2 salt the same as the IV? | The `native` provider | Open |
| K9 | Exit codes, and the language/code page of the console output (cp1254?) | Logs | Open |
| K10 | The exact addresses to download the root and intermediate certificates from; the CRL (SİL) addresses | `tsa.roots_dir`; CRL download and check (`[tsa] crl_urls`, otherwise the distribution points in the certificates; the program has no address written into it — [TIME-STAMPING.md](TIME-STAMPING.md) section 4) | Open |

### 4. Connection test (during installation)

In the web interface the **Ayarlar → Zaman damgası** (Settings → Time stamping) wizard does steps
2–7 in the same order: choosing Java, uploading the Zamane client (a SHA-256 comparison if it is not
a known release, and `approve-jar` on the console), the root certificates and the legal
fingerprints, the customer details (tried with a credit query when they are saved), the stamp test
on the test server, the switch to production ([SETTINGS.md](SETTINGS.md) section 4). This release
knows no Zamane release: a client uploaded from the browser always waits for `approve-jar` on the
console, at the earliest after `jar_hold_hours` (default 24). Meanwhile the other steps (roots,
customer details, threshold) can be saved; the customer details cannot be tried with a credit query
before the client is active (the warning "Kontör sorgusu yapılmadı", the credit was not queried):
do that with "Kontör sorgula" (Query credit) once the client is approved. To avoid the wait,
install the client during the installation with `-ZamaneJar` ([INSTALL.md](INSTALL.md) section 7).
The steps below are the console way.

1. Ask for a test user (the e-mail below). Decide **before** the first successful seal what happens
   until the user arrives ([FIRST-STEPS.md](FIRST-STEPS.md) section 3): start the chain on the
   go-live day (`[seal] first_day`), or seal during the test period as well; the choice is the
   owner's. Days sealed during the test period stay test-stamped for good (those stamped more than
   48 hours after the end of their day are also marked "geç damgalandı" (stamped late) for good);
   so that they can be verified, the root the test stamps chain to must stay in the `kamusm-roots`
   folder as long as those days exist (K10, verify on site: "sahada doğrula"). **Do not use
   `provider = "mock"` on the server:** the mock's root is trusted only while `provider = "mock"`;
   once the provider is switched to Kamu SM, the mock-stamped days cannot be verified
   (`R20-verify`). If mock was used on a trial server, do not carry the trial data over to
   production, and after switching to the real provider delete the `state\mock-tsa` folder (the
   mock's private keys).
2. Download the Zamane ZIP from Kamu SM's page, compare it with the SHA-256 on the page, and put the
   jar file under `C:\ProgramData\ARCILOGGER\zamane\`. Install Java 8 (Eclipse Temurin 8 JRE).
3. Download Kamu SM's root certificates from `sertifikalar.kamusm.gov.tr` and put them under
   `C:\ProgramData\ARCILOGGER\kamusm-roots\`; compare their SHA-256 fingerprints with the values
   Kamu SM publishes, and record them. Write the fingerprints you compared into the
   `tsa.legal_root_fingerprints` list: ARCILOGGER shows a day (report, seal calendar, evidence
   package) as "legal grade" ("yasal sınıf") only if the stamp's chain reaches one of these roots;
   while the list is empty, no day is shown so. Days stamped by Kamu SM's production server are
   then not shown as test stamps either: the report, the sealing page and the evidence package say
   "Kamu SM üretim damgası olarak beyan edilmiş; kök parmak izi tanımlı değil" (declared as a Kamu
   SM production stamp; no root fingerprint defined) and give the fingerprint to compare.
   `root_sha256` in the `tsa-test` output shows the root the stamp chains to.
   **This step comes before `tsa-test`:**
   `tsa-test` first takes the stamp (1 credit) and then verifies it with these roots; without roots
   it ends, the credit already spent, with the error "no pinned root certificates". The nightly
   sealing does not work without roots either.
4. Store the credentials (the installer creates the secret store's key with `secret init`):
   `secret set kamusm.customer`, `secret set kamusm.password`. The commands run with their full
   path in an administrator PowerShell:
   `& "C:\Program Files\ARCILOGGER\venv\Scripts\arcilogger-core.exe" secret set kamusm.customer`.
   Then `& "C:\Program Files\ARCILOGGER\scripts\Set-ArciVaultAcl.ps1"`: every `secret set` at the
   console renews the `secrets.json` file and drops the write right of the management service
   (ArciAdmin) ([SETTINGS.md](SETTINGS.md) section 7). Values saved with the Kamu SM wizard in the
   web interface do not need this.
5. `arcilogger-core.exe credit` → is the credit read? (K4)
6. `arcilogger-core.exe tsa-test` → a random 1 KB file is stamped and verified; the output shows the
   genTime, serial number, TSA name and certificate validity. The resulting `.zd` file answers
   questions K1/K5/K6; it is kept as a sample for the regression tests.
7. If it succeeds, move to production ([INSTALL.md](INSTALL.md) section 10, "Switching to
   production"): buy credits, store the customer number and password of the production account
   again with `secret set` (whether the test credentials are valid in production has not been
   verified), and in `[tsa]` set `url = "http://zd.kamusm.gov.tr"` and write the SHA-256
   fingerprint of the Kamu SM root into the `legal_root_fingerprints` list (if the list is empty,
   no stamp is shown as legal grade). The API loads the changed configuration by itself within a few
   seconds; the red "test damgası" (test stamp) warning goes away without a restart.

#### Test user request e-mail (draft)

The request goes to Kamu SM in Turkish: send the Turkish draft of section 4 of the Turkish part,
filled in. What it says, in English:

> *Translation for the reader only; send the Turkish draft above.*
>
> To: bilgi@kamusm.gov.tr\
> Subject: Zamane test user request
>
> Hello,
>
> We would like to test the Zamane console client in order to seal our internal log records daily
> with a time stamp. We request a test user for the test server (tzd.kamusm.gov.tr).
>
> Company name: …\
> Tax number: …\
> Address: …\
> Landline phone: …\
> Contact person: …\
> Mobile phone: …\
> Contact e-mail: …
>
> Kind regards,\
> *name and surname*

### 5. Independent verification (for the auditor)

```bash
# .zd bir TimeStampResp ise:
openssl ts -verify -in manifest-2026-10-12.json.zd -data manifest-2026-10-12.json -CAfile kamusm-kok.pem
# yalnızca TimeStampToken ise:
openssl ts -verify -token_in -in manifest-2026-10-12.json.zd -data manifest-2026-10-12.json -CAfile kamusm-kok.pem
# Kamu SM'nin kendi kontrolü:
java -jar tss-client-console-3.1.33.jar -CC manifest-2026-10-12.json manifest-2026-10-12.json.zd
```

The comments are in Turkish: the first command is for a `.zd` that is a `TimeStampResp`, the second
for one that is only a `TimeStampToken`, the third is Kamu SM's own check.

ARCILOGGER's test tokens are also verified with `openssl ts -verify` in the automated tests.

### 6. Long-term validity

A time stamp is valid as long as the TSA certificate is valid. Every day `tsa_cert_not_after` is
written into the status record. `[tsa] renew_before_days` (default 180) days before the
certificate expires, the `Renew` task seals the hashes of the affected stamps with a new stamp in a
renewal record ([TIME-STAMPING.md](TIME-STAMPING.md) section 3). Card 5 of the Uyum Durumu
(compliance status) page shows the end date of the last stamp's TSA certificate and the days left;
180 days before, it turns **Dikkat** (Attention), and once the certificate has expired **Sorun**
(Problem) ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 2.5).
