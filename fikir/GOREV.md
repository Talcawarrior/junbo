# Fikir avi - gunluk gorev talimati

Bu dosyayi Claude uygulamasindaki zamanlanmis gorev ("Junbo fikir avi", her gun 07:30) her calismada okur
ve uygular. Talimati degistirmek icin bu dosyayi duzenle; gorevi yeniden kurmak gerekmez.
Kullanicinin istegi (2026-12-12): "bu botu iyilestirmek icin bir sistem kur ... yeni strateji, formul,
uygulama varsa incelesin, mantikli gelirse test ortaminda denesin ... sehir ve kaynak bazinda back test
etsin, eger karli birsey cikarsa bana haber versin, cikmazsa haber vermesin".

## Kesin kurallar

1. Canli bota, servise, `.env`'e, `bot.db`'ye YAZMA; bot kodunu degistirme; restart yok; git commit/push yok.
   Bot PAPER modda kalir; gercek islem, emir, cuzdan islemi asla.
2. Internetten kod indirip CALISTIRMA, depo klonlama. Yalniz fikirleri oku (baslik, aciklama, README metni).
3. Test kodu yalniz kart klasorune yazilir (`C:\JUNBO data\arastirma\kartlar\<id>\`); veri yalniz `fikir.veri`
   ile ve salt okunur. Kodda Turkce karakter kullanma (ASCII).
4. BILDIRIM: yalniz `sonuc` komutu `"gecti": true` dondururse PushNotification gonder. Hata, bos gun,
   gecmeyen kart, Polymarket alan degisikligi dahil baska HICBIR durumda bildirim gonderme.
5. Gunluk butce: en fazla 40 kayit elenir, en fazla 3 yeni kart acilir, en fazla 2 kart test edilir.
6. ECC GateGuard kancasi ilk Bash/Write oncesi bilgi isterse kisaca ver (istek: "gunluk fikir avi gorevi",
   komutun ne yaptigi) ve ayni komutu tekrar dene.

Calisma klasoru: `C:\Users\fdemir\Documents\New project\junbo`. Tum komutlar oradan calisir.

## Adimlar

1. **Topla:** `python fikir/calistir.py topla` (HN, GitHub, arXiv, Polymarket surum notlari, varsa Reddit,
   `x_gelen.txt`, Polymarket alan bekcisi). Hata olan kaynak bir sonraki gun kendiliginden telafi edilir.
2. **Web taramasi (Reddit ve X icin):** WebSearch ile en fazla 3 arama: "polymarket weather strategy",
   "polymarket temperature market bot", "kalshi weather trading strategy" (son 7 gun). Somut bir kural iceren
   yeni sonuclar icin (en fazla 5):
   `python fikir/calistir.py ekle "<url>" --kaynak web --baslik "<baslik>" --metin "<1-2 cumle ozet>"`.
   Arama motorunun gosterdigi kadarini kullan; giris duvari, bot korumasi asma.
3. **Ele:** `python fikir/calistir.py yeni`. Her kayit icin once baslik ve metne bak; yalniz somut, yeni bir
   kural varsa linki (WebFetch) ac.
   - Kart ac (gunde en fazla 3): Polymarket sicaklik marketleri (ya da hava marketi mikro yapisi) icin
     BIZIM veriyle test edilebilir somut bir kural varsa:
     `python fikir/calistir.py kart <id> --baslik "..." --iddia "..." --test-plani "..." --tip ek|yerine`
     (`ek`: mevcut METAR-peak'e eklenir; `yerine`: onun yerine gecer ve canli tabani yenmek zorunda).
   - Reddet (bir kisa ASCII cumleyle): `python fikir/calistir.py red <id> --not "<neden>"`.
   - Onceden test edilip SONUCSUZ cikanlar (aynisiysa reddet; ozunde farkli bir kural varsa kart olabilir):
     5/10 dk hizli METAR gozlemi (piyasa zirveyi ~10 dk'da fiyatliyor), iki tarafli market making (zarar),
     favori-longshot (ucuz kovaya NO / favoriye YES karsiz), zirveden once erken giris (2026-11-23 kapatildi),
     merkez +/- kova spread stratejisi (2 ayda -854 USD, 2026-11-18 kapatildi), likidite odulu kotasyonu,
     2024-2026 HF verisinde basit stratejiler (piyasa kalibre).
   - Elimizdeki veri: Polymarket sicaklik marketleri + resmi sonuc (Agustos 2026+), YES emir defteri en iyi
     alis/satis (2026-08-05'ten; 2026-09-28 -> 11-11 BOS), market fiyat goruntuleri (Agustos+), METAR
     gozlemleri (2026-08-01+), 8 Open-Meteo modeli + heat_mos tahminleri (cekilis zamaniyla), kaynak bazinda
     gecmis tahmin hatalari, canli METAR-peak betleri (taban), HF hava islemleri
     (`C:\JUNBO data\research\hf_polymarket`, salt okunur). Bunlarla test edilemeyen fikir reddedilir.
4. **Test et (gunde en fazla 2, en eski once):** `python fikir/calistir.py kartlar`. Her kart icin:
   - Kart klasorundeki `deneme.py` sablonunu karta gore doldur. Sablon docstring'indeki kurallar zorunlu:
     dolum karar anindan SONRAKI ilk emir defteri fiyatiyla (`veri.ilk_fiyat`), tahmin/METAR yalniz o ana
     kadar sisteme dusmus olanlar, parametreler sabit (sonuca bakip parametre arama YOK; gerekirse ilk yarida
     sec, yalniz ikinci yarinin islemlerini yaz), her islemde `sehir` (ICAO) ve uygunsa `kaynak` doldur.
   - Calistir: `python "<klasor>\deneme.py"`, sonra
     `python fikir/calistir.py sonuc <id> --islemler "<klasor>\islemler.json"`.
   - Veriyle test edilemiyorsa: `python fikir/calistir.py test-edilemez <id> --not "<neden>"`.
   - Her kart BIR kez test edilir; `sonuc`tan sonra kart yeniden test edilmez, esikler gevsetilmez.
5. **Pazartesi ise:** `python fikir/calistir.py haftalik` (dosyaya yazar; bildirim yok).
6. **Bildirim:** yalniz bugun `"gecti": true` olan kart varsa, kart basina tek satir PushNotification:
   `Junbo fikir avi: kart #<id> "<baslik>" kapidan gecti (islem <n>, PnL <pnl> USD, ROI <roi>). Rapor: <rapor>`
   Kapidan gecen sonuc canli bota uygulanmaz; kullanicinin onayi gerekir.
7. Bitirirken kisa ozet yaz (toplanan, elenen, acilan kart, test edilen kart sayisi). Bildirim yok.
