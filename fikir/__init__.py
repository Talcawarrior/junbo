"""Fikir avi (2026-12-12): gunluk kaynak taramasi, hipotez karti, zaman-guvenli backtest, karar kapisi.

Akis (GELISTIRICI_NOTLARI S30, kural 12.11):
  1. ``calistir.py topla``: kaynaklar (HN, GitHub, arXiv, Polymarket surum notlari, istege bagli Reddit,
     ``x_gelen.txt``) ve Polymarket alan bekcisi yeni kayitlari kutuya (``fikir.db``) yazar.
  2. Zamanlanmis Claude gorevi kayitlari eler: ``red`` ya da ``kart`` (test edilebilir hipotez).
  3. Kart testi repo DISINDA (``<JUNBO_DATA_DIR>/arastirma/kartlar/<id>/deneme.py``) ``veri`` ile yazilir.
  4. ``calistir.py sonuc``: onceden yazilmis esiklerle karar kapisi (``kapi.degerlendir``).
Kullaniciya YALNIZ kapidan gecen sonuc bildirilir. Canli bota, bot.db'ye ve bot koduna yazilmaz;
paper mode degismez; internetten kod indirilip calistirilmaz.
"""
