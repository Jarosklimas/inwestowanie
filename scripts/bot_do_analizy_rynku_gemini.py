import yfinance as yf
import pandas as pd
import numpy as np
from datetime import datetime
import warnings
import json
import os
import argparse
import requests
import time
import random

warnings.filterwarnings('ignore')

PLIK_PORTFELA = "scripts/invest_grupy.json"
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip(' \'"')
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip(' \'"')

domyslne_grupy = {"💼 MÓJ PORTFEL": ['PKO.WA', 'AAPL', 'EURUSD=X', 'GC=F']}

# ==========================================
# PROFILE I WAGI INTERWAŁÓW
# ==========================================
WAGI_PROFILI = {
    "scalping": {"30m": 15, "1h": 45, "4h": 30, "1d": 10},
    "swing":    {"1h": 10, "4h": 20, "1d": 40, "1wk": 30},
    "invest":   {"1h": 5,  "4h": 10, "1d": 35, "1wk": 50},
}

# 4h jest wyliczane lokalnie przez resampling świec 1h (Yahoo nie wspiera natywnie interwału 4h)
KONFIG_INTERWALOW = {"30m": "1mo", "1h": "6mo", "4h": "6mo", "1d": "2y", "1wk": "10y"}

def zaladuj_portfel():
    if not os.path.exists(PLIK_PORTFELA):
        with open(PLIK_PORTFELA, 'w', encoding='utf-8') as f:
            json.dump(domyslne_grupy, f, indent=4, ensure_ascii=False)
        return domyslne_grupy
    with open(PLIK_PORTFELA, 'r', encoding='utf-8') as f:
        return json.load(f)

def zapisz_portfel(grupy):
    with open(PLIK_PORTFELA, 'w', encoding='utf-8') as f:
        json.dump(grupy, f, indent=4, ensure_ascii=False)

def _podziel_wiadomosc(tekst, limit=3800):
    czesci, bufor = [], ""
    for linia in tekst.splitlines(keepends=True):
        if len(bufor) + len(linia) > limit and bufor:
            czesci.append(bufor.strip())
            bufor = ""
        bufor += linia
    if bufor.strip():
        czesci.append(bufor.strip())
    return czesci

def wyslij_telegram(wiadomosc, sciezka_do_pliku=None):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ Brak kluczy Telegram.")
        return
    try:
        ma_plik = bool(sciezka_do_pliku and os.path.exists(sciezka_do_pliku))
        if not (ma_plik and len(wiadomosc) <= 1000):
            url_msg = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
            for czesc in _podziel_wiadomosc(wiadomosc, limit=3800):
                r = requests.post(url_msg, data={"chat_id": TELEGRAM_CHAT_ID, "text": czesc, "parse_mode": "HTML"}, timeout=15)
                if r.status_code != 200:
                    print(f"❌ Telegram msg {r.status_code}: {r.text[:150]}")

        if ma_plik:
            url_doc = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendDocument"
            caption = wiadomosc if len(wiadomosc) <= 1000 else f"📎 <b>Pełny raport Excel: {os.path.basename(sciezka_do_pliku)}</b>"
            with open(sciezka_do_pliku, 'rb') as plik:
                r = requests.post(url_doc, data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption, "parse_mode": "HTML"}, files={'document': plik}, timeout=30)
            if r.status_code != 200:
                print(f"❌ Telegram doc {r.status_code}: {r.text[:150]}")
            else:
                print("✅ Raport wysłany na Telegram!")
    except Exception as e:
        print(f"❌ Błąd TG: {e}")

def ocena_ryzyka(atr_proc):
    if pd.isna(atr_proc) or atr_proc == 'Brak': return "⚪ Nieznane"
    if atr_proc < 1.5: return f"🟢 Niskie ({atr_proc}%)"
    elif atr_proc <= 4.0: return f"🟡 Średnie ({atr_proc}%)"
    elif atr_proc <= 8.0: return f"🔴 Wysokie ({atr_proc}%)"
    else: return f"💀 BARDZO WYSOKIE ({atr_proc}%)"

def ocena_rsi(rsi):
    if pd.isna(rsi): return "⚪ Brak"
    if rsi < 30: return f"🟢 Mocno wyprzedany ({rsi})"
    elif rsi < 40: return f"🟡 Wyprzedany ({rsi})"
    elif rsi > 75: return f"🔴 Mocno wykupiony ({rsi})"
    elif rsi > 60: return f"🟡 Lekko wykupiony ({rsi})"
    else: return f"⚪ Neutralny ({rsi})"

# ==========================================
# SILNIK WSKAŹNIKÓW MATEMATYCZNYCH + BATCH YAHOO
# ==========================================
def _wyczysc_ohlc(dane, min_wierszy=35):
    """Normalizuje kolumny OHLC i usuwa puste/błędne świece (chroni przed NaN w Cenie i ATR)."""
    if dane is None or not isinstance(dane, pd.DataFrame) or dane.empty:
        return None
    df = dane.copy()
    if isinstance(df.columns, pd.MultiIndex):
        poziom0 = set(df.columns.get_level_values(0))
        if {"Close", "High", "Low"}.issubset(poziom0):
            df.columns = df.columns.get_level_values(0)
        else:
            df.columns = df.columns.get_level_values(-1)
    df = df.loc[:, ~df.columns.duplicated()]
    if not {"Close", "High", "Low"}.issubset(df.columns):
        return None

    for col in ("Open", "High", "Low", "Close", "Volume"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df[df["Close"].notna() & (df["Close"] > 0)].copy()
    if df.empty:
        return None

    # Jeśli dla poprawnego Close brakuje High/Low (częste na mniej płynnych spółkach), uzupełnij Close
    df["High"] = df["High"].fillna(df["Close"])
    df["Low"] = df["Low"].fillna(df["Close"])
    df = df.dropna(subset=["Close", "High", "Low"])

    if len(df) < min_wierszy:
        return None
    return df


def _resampluj_do_4h(df_1h):
    """Buduje świece 4h ze świec 1h (Yahoo Finance nie zwraca natywnie 4h)."""
    df_clean = _wyczysc_ohlc(df_1h, min_wierszy=20)
    if df_clean is None or not isinstance(df_clean.index, pd.DatetimeIndex):
        return None
    agg_map = {
        col: fn
        for col, fn in (
            ("Open", "first"),
            ("High", "max"),
            ("Low", "min"),
            ("Close", "last"),
            ("Volume", "sum"),
        )
        if col in df_clean.columns
    }
    df_4h = df_clean.resample("4h").agg(agg_map).dropna(subset=["Close", "High", "Low"])
    return df_4h if len(df_4h) >= 35 else None


def oblicz_wskazniki_z_df(dane):
    """Wylicza komplet wskaźników technicznych z oczyszczonego DataFrame OHLC."""
    try:
        df = _wyczysc_ohlc(dane, min_wierszy=35)
        if df is None:
            return None

        c = df['Close']
        h = df['High']
        l = df['Low']

        df['SMA_50'] = c.rolling(50).mean()
        df['SMA_200'] = c.rolling(200).mean()

        delta = c.diff()
        zysk = delta.where(delta > 0, 0.0).ewm(alpha=1/14, adjust=False).mean()
        strata = (-delta.where(delta < 0, 0.0)).ewm(alpha=1/14, adjust=False).mean()
        rs = zysk / strata.replace(0, np.nan)
        rsi_seria = 100.0 - (100.0 / (1.0 + rs))
        df['RSI'] = rsi_seria.where(strata != 0, np.where(zysk > 0, 100.0, 50.0))

        ema12 = c.ewm(span=12, adjust=False).mean()
        ema26 = c.ewm(span=26, adjust=False).mean()
        df['MACD'] = ema12 - ema26
        df['Signal'] = df['MACD'].ewm(span=9, adjust=False).mean()

        sma20 = c.rolling(20).mean()
        std20 = c.rolling(20).std()
        df['BB_Up'] = sma20 + 2 * std20
        df['BB_Low'] = sma20 - 2 * std20

        l14, h14 = l.rolling(14).min(), h.rolling(14).max()
        df['Stoch_K'] = 100 * ((c - l14) / (h14 - l14).replace(0, np.nan))
        tp = (h + l + c) / 3
        sma_tp = tp.rolling(20).mean()
        mad = tp.rolling(20).apply(lambda x: np.abs(x - x.mean()).mean(), raw=True)
        df['CCI'] = (tp - sma_tp) / (0.015 * mad.replace(0, np.nan))

        hl = h - l
        hc = (h - c.shift(1)).abs()
        lc = (l - c.shift(1)).abs()
        tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
        # Wilder's ATR (ewm) — odporny na pojedyncze dziury i standardowy matematycznie
        df['ATR'] = tr.ewm(alpha=1/14, adjust=False).mean()

        cena = float(c.iloc[-1])
        atr = float(df['ATR'].iloc[-1])
        rsi = float(df['RSI'].iloc[-1])
        macd = float(df['MACD'].iloc[-1])
        sygnal = float(df['Signal'].iloc[-1])

        if not np.isfinite(cena) or cena <= 0:
            return None
        if not np.isfinite(rsi):
            rsi = 50.0
        if not np.isfinite(atr) or atr < 0:
            atr = 0.0

        macd_trend = "📈 Wzrostowy" if macd > sygnal else "📉 Spadkowy"
        macd_crossover = (
            "🔥 Świeży Bullish!"
            if (macd > sygnal and float(df['MACD'].iloc[-2]) <= float(df['Signal'].iloc[-2]))
            else (
                "💀 Świeży Bearish!"
                if (macd < sygnal and float(df['MACD'].iloc[-2]) >= float(df['Signal'].iloc[-2]))
                else "⚪ Trwający Trend"
            )
        )

        stan_krzyza = "⚪ Neutralny"
        if len(df) >= 200:
            s50, s200 = float(df['SMA_50'].iloc[-1]), float(df['SMA_200'].iloc[-1])
            if np.isfinite(s50) and np.isfinite(s200):
                if s50 > s200: stan_krzyza = "✨ Złoty Krzyż (Hossa)"
                elif s50 < s200: stan_krzyza = "☠️ Krzyż Śmierci (Bessa)"

        atr_proc = round((atr / cena) * 100, 2) if atr > 0 else 0.0
        sl = round(cena - 2.0 * atr, 4) if atr > 0 else "Brak"
        tp1 = round(cena + 3.0 * atr, 4) if atr > 0 else "Brak"
        tp2 = round(cena + 5.0 * atr, 4) if atr > 0 else "Brak"

        lokalna_decyzja = "⚪ Czekaj"
        if macd > sygnal and rsi < 60: lokalna_decyzja = "🟢 KUPUJ"
        elif macd < sygnal and rsi > 40: lokalna_decyzja = "🔴 SPRZEDAJ"

        stoch_val = float(df['Stoch_K'].iloc[-1])
        cci_val = float(df['CCI'].iloc[-1])

        return {
            "Cena": round(cena, 4),
            "Lokalna_Decyzja": lokalna_decyzja,
            "Stan_Trendu": stan_krzyza,
            "MACD_Trend": macd_trend,
            "MACD_Crossover": macd_crossover,
            "Radar_RSI": ocena_rsi(round(rsi, 1)),
            "Radar_Ryzyka": ocena_ryzyka(atr_proc),
            "Stoch": round(stoch_val, 1) if np.isfinite(stoch_val) else "Brak",
            "CCI": round(cci_val, 1) if np.isfinite(cci_val) else "Brak",
            "Stop_Loss": sl,
            "Take_Profit_1": tp1,
            "Take_Profit_2": tp2,
            "Surowy_RSI": round(rsi, 1),
            "Surowy_ATR%": atr_proc
        }
    except Exception:
        return None


def _wyciagnij_df_tickera(df_batch, ticker, pojedynczy=False):
    """Wyciąga DataFrame OHLC dla jednego tickera z wyniku yf.download (MultiIndex lub płaski)."""
    if df_batch is None or not isinstance(df_batch, pd.DataFrame) or df_batch.empty:
        return None
    if isinstance(df_batch.columns, pd.MultiIndex):
        lvl0 = df_batch.columns.get_level_values(0)
        lvl1 = df_batch.columns.get_level_values(1)
        if ticker in lvl0:
            return df_batch[ticker].copy()
        if ticker in lvl1:
            return df_batch.xs(ticker, axis=1, level=1).copy()
        return None
    if pojedynczy and "Close" in df_batch.columns:
        return df_batch.copy()
    return None


def pobierz_dane_wskaznikow(ticker, interwal, zakres):
    try:
        if interwal == "4h":
            dane_1h = yf.download(ticker, period=zakres, interval="1h", progress=False)
            dane = _resampluj_do_4h(dane_1h)
        else:
            dane = yf.download(ticker, period=zakres, interval=interwal, progress=False)
        return oblicz_wskazniki_z_df(dane)
    except Exception:
        return None


def pobierz_interwal_batch(tickery, interwal, zakres, rozmiar_paczki=25):
    """Pobiera dane OHLC paczkami z Yahoo Finance i ponawia próbę dla brakujących tickerów."""
    wyniki_df = {}
    brakujace = []

    for i in range(0, len(tickery), rozmiar_paczki):
        paczka = tickery[i:i + rozmiar_paczki]
        try:
            if len(paczka) == 1:
                df_batch = yf.download(paczka[0], period=zakres, interval=interwal, progress=False)
            else:
                df_batch = yf.download(
                    paczka,
                    period=zakres,
                    interval=interwal,
                    group_by="ticker",
                    progress=False,
                    threads=True,
                )
        except Exception:
            df_batch = None

        for t in paczka:
            df_t = _wyciagnij_df_tickera(df_batch, t, pojedynczy=(len(paczka) == 1))
            if _wyczysc_ohlc(df_t, min_wierszy=35) is not None:
                wyniki_df[t] = df_t
            else:
                brakujace.append(t)

        time.sleep(random.uniform(0.8, 1.4))

    # Pojedyncze ponowienie dla tickerów, które nie przeszły w paczce (np. chwilowy limit 429)
    for t in brakujace:
        zakresy_prob = [zakres, "3mo"] if (interwal == "1h" and zakres != "3mo") else [zakres]
        for z in zakresy_prob:
            try:
                df_solo = yf.download(t, period=z, interval=interwal, progress=False)
                if _wyczysc_ohlc(df_solo, min_wierszy=35) is not None:
                    wyniki_df[t] = df_solo
                    break
            except Exception:
                pass
            time.sleep(random.uniform(0.4, 0.7))

    return wyniki_df

# ==========================================
# DYNAMICZNY SYSTEM OCENY (ZALEŻNY OD PROFILU)
# ==========================================
def oblicz_confidence_i_decyzje(dane_spolki, wagi_profilu, glowny_interwal):
    # Jeśli brakuje głównego interwału (np. 1wk dla młodej spółki), opieramy się na 1d lub innym dostępnym
    if not isinstance(dane_spolki, dict) or not dane_spolki:
        return None, "⚫ BRAK DANYCH (Yahoo)", []

    kotwica = (
        glowny_interwal
        if glowny_interwal in dane_spolki
        else ("1d" if "1d" in dane_spolki else next(iter(dane_spolki)))
    )

    score_total = 0.0
    suma_wag_dostepnych = 0
    powody = []

    for interwal, waga in wagi_profilu.items():
        if interwal in dane_spolki:
            d = dane_spolki[interwal]
            punkty_lokalne = 50 
            
            if "Wzrostowy" in d["MACD_Trend"]: punkty_lokalne += 15
            else: punkty_lokalne -= 15
            
            if d["Surowy_RSI"] < 40: punkty_lokalne += 15
            elif d["Surowy_RSI"] > 70: punkty_lokalne -= 15
            
            if "Złoty Krzyż" in d["Stan_Trendu"]: punkty_lokalne += 20
            elif "Krzyż Śmierci" in d["Stan_Trendu"]: punkty_lokalne -= 20
            
            punkty_lokalne = max(0, min(100, punkty_lokalne))
            score_total += punkty_lokalne * waga
            suma_wag_dostepnych += waga

    if suma_wag_dostepnych == 0:
        return None, "⚫ BRAK DANYCH (Yahoo)", []

    confidence = int(round(score_total / suma_wag_dostepnych))

    # --- NOWOŚĆ: DYNAMICZNE KOTWICZENIE ---
    # Bonusy są przyznawane na podstawie głównego interwału (lub dostępnego fallbacku)
    dg = dane_spolki[kotwica]
    
    if "wyprzedany" in dg["Radar_RSI"].lower():
        powody.append(f"🟢 Szansa z RSI ({kotwica.upper()}): {dg['Radar_RSI']}")
    if "Wzrostowy" in dg["MACD_Trend"]:
        powody.append(f"📈 Trend MACD ({kotwica.upper()}) idzie w górę")

    # --- NOWOŚĆ: VETO I KARY ---
    # 1. SCALPING VETO: Nie kupujemy na spadającym mikro-trendzie!
    if glowny_interwal == "1h":
        if "Spadkowy" in dg["MACD_Trend"]:
            confidence = max(0, confidence - 25)
            powody.append("⚠️ SCALPING VETO: Trend MACD 1H jest spadkowy!")
        # Jeśli 4H też krwawi, uciekamy.
        if "Bearish" in dane_spolki.get("4h", {}).get("MACD_Crossover", ""):
            confidence = max(0, confidence - 20)
            powody.append("⚠️ SCALPING VETO: 4H ma sygnał spadkowy!")

    # 2. INVEST/SWING VETO: Szacunek dla trendu wyższego rzędu
    dwk = dane_spolki.get("1wk", {})
    if "Krzyż Śmierci" in dwk.get("Stan_Trendu", "") and glowny_interwal != "1h":
        confidence = max(0, confidence - 30)
        powody.append("⚠️ OSTRZEŻENIE: Główny trend (1wk) jest spadkowy!")

    # DECYZJA OSTATECZNA
    if confidence >= 80: decyzja = f"🔥 SILNY KUPUJ (Conf: {confidence}/100)"
    elif confidence >= 65: decyzja = f"🟢 KUPUJ (Conf: {confidence}/100)"
    elif confidence >= 55: decyzja = f"🟡 SPEKULACJA (Conf: {confidence}/100)"
    elif confidence <= 25: decyzja = f"🚨 UCIEKAJ (Conf: {confidence}/100)"
    elif confidence <= 40: decyzja = f"🔴 SPRZEDAJ (Conf: {confidence}/100)"
    else: decyzja = f"⚪ CZEKAJ (Conf: {confidence}/100)"

    return confidence, decyzja, powody

# ==========================================
# GŁÓWNA PĘTLA I GENEROWANIE EXCELA
# ==========================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument('--profil', type=str, default="swing", choices=["scalping", "swing", "invest"], help="Profil ważenia interwałów")
    args = parser.parse_args()

    # USTALENIE GŁÓWNEGO INTERWAŁU W ZALEŻNOŚCI OD PROFILU
    glowny_interwal_dla_profilu = {"scalping": "1h", "swing": "1d", "invest": "1wk"}[args.profil]

    moje_grupy = zaladuj_portfel()
    wagi = WAGI_PROFILI[args.profil]
    print(f"🚀 Uruchamiam QUANT bota | Profil: {args.profil.upper()} | Baza analizy: {glowny_interwal_dla_profilu.upper()}")

    interwaly_profilu = {iv: KONFIG_INTERWALOW[iv] for iv in wagi.keys() if iv in KONFIG_INTERWALOW}

    # Deduplikacja: zachowujemy pierwsze przypisanie (💼 MÓJ PORTFEL ma priorytet)
    wyniki_wszystkie = {}
    for nazwa_grupy, lista_spolek in moje_grupy.items():
        for spolka in lista_spolek:
            if spolka not in wyniki_wszystkie:
                wyniki_wszystkie[spolka] = {"Grupa": nazwa_grupy, "Dane": {}}

    lista_unikalnych = list(wyniki_wszystkie.keys())
    print(f"📋 Skanuję {len(lista_unikalnych)} unikalnych spółek (batch Yahoo Finance)...")

    # Pobieramy interwały paczkami; 4h wyliczamy lokalnie ze świec 1h (bez dodatkowych zapytań HTTP)
    interwaly_do_pobrania = [iv for iv in interwaly_profilu.keys() if iv != "4h"]
    if "4h" in interwaly_profilu and "1h" not in interwaly_do_pobrania:
        interwaly_do_pobrania.insert(0, "1h")

    cache_1h = {}
    for interwal in interwaly_do_pobrania:
        zakres = KONFIG_INTERWALOW[interwal]
        print(f"  📡 Pobieram [{interwal}] ({zakres})...", flush=True)
        df_mapa = pobierz_interwal_batch(lista_unikalnych, interwal, zakres, rozmiar_paczki=25)
        if interwal == "1h":
            cache_1h = df_mapa
        ok_cnt = 0
        for spolka, df_raw in df_mapa.items():
            wynik = oblicz_wskazniki_z_df(df_raw)
            if wynik:
                wyniki_wszystkie[spolka]["Dane"][interwal] = wynik
                ok_cnt += 1
        print(f"     ✅ [{interwal}]: {ok_cnt}/{len(lista_unikalnych)} spółek", flush=True)

    if "4h" in interwaly_profilu:
        ok_4h = 0
        for spolka, df_1h in cache_1h.items():
            df_4h = _resampluj_do_4h(df_1h)
            wynik_4h = oblicz_wskazniki_z_df(df_4h)
            if wynik_4h:
                wyniki_wszystkie[spolka]["Dane"]["4h"] = wynik_4h
                ok_4h += 1
        print(f"  🔄 [4h] (resample z 1h): {ok_4h}/{len(lista_unikalnych)} spółek", flush=True)

    # 1. Tworzenie Głównej Zakładki Podsumowania (bez cichego znikania spółek!)
    lista_podsumowania = []
    lista_brakow = []
    alerty_telegram = []
    kolumna_interw = glowny_interwal_dla_profilu.upper()

    for spolka, info in wyniki_wszystkie.items():
        conf, decyzja, powody = oblicz_confidence_i_decyzje(info["Dane"], wagi, glowny_interwal_dla_profilu)

        # Fallback: główny interwał -> 1d -> dowolny inny dostępny interwał
        dg = (
            info["Dane"].get(glowny_interwal_dla_profilu)
            or info["Dane"].get("1d")
            or next(iter(info["Dane"].values()), None)
        )

        if not dg or conf is None:
            lista_brakow.append({
                "Grupa": info["Grupa"],
                "Symbol": spolka,
                "Powód": "Brak danych OHLC z Yahoo Finance (błędny ticker, brak notowań lub < 35 świec)",
                "Sprawdź na Yahoo": f"https://finance.yahoo.com/quote/{spolka}",
            })
            lista_podsumowania.append({
                "Grupa": info["Grupa"],
                "Symbol": spolka,
                "Cena": "—",
                "REKOMENDACJA": "⚫ BRAK DANYCH (Yahoo)",
                "Confidence Score": None,
                f"Stop_Loss ({kolumna_interw})": "—",
                f"TP 1 ({kolumna_interw})": "—",
                f"TP 2 ({kolumna_interw})": "—",
                f"Trend ({kolumna_interw})": "—",
                f"MACD Trend ({kolumna_interw})": "—",
                f"RSI Radar ({kolumna_interw})": "—",
                f"Ryzyko ({kolumna_interw})": "—",
            })
            continue

        lista_podsumowania.append({
            "Grupa": info["Grupa"],
            "Symbol": spolka,
            "Cena": dg.get("Cena", "—"),
            "REKOMENDACJA": decyzja,
            "Confidence Score": conf,
            f"Stop_Loss ({kolumna_interw})": dg.get("Stop_Loss", "—"),
            f"TP 1 ({kolumna_interw})": dg.get("Take_Profit_1", "—"),
            f"TP 2 ({kolumna_interw})": dg.get("Take_Profit_2", "—"),
            f"Trend ({kolumna_interw})": dg.get("Stan_Trendu", "—"),
            f"MACD Trend ({kolumna_interw})": dg.get("MACD_Trend", "—"),
            f"RSI Radar ({kolumna_interw})": dg.get("Radar_RSI", "—"),
            f"Ryzyko ({kolumna_interw})": dg.get("Radar_Ryzyka", "—")
        })

        if conf >= 65 or conf <= 35:
            alerty_telegram.append((
                0 if info["Grupa"] == "💼 MÓJ PORTFEL" else 1,
                -conf,
                spolka,
                info["Grupa"],
                dg,
                decyzja,
                powody,
                conf,
            ))

    ok_spolek = len(lista_unikalnych) - len(lista_brakow)
    wiadomosc_telegram = f"<b>🤖 QUANT RADAR PRO | Profil: {args.profil.upper()}</b>\n"
    wiadomosc_telegram += f"<i>Kotwica analizy i TP/SL wyliczone z wykresu {glowny_interwal_dla_profilu.upper()}</i>\n"
    wiadomosc_telegram += f"📊 Yahoo: {ok_spolek} ✅ | Brak danych: {len(lista_brakow)} ⚫\n\n"
    alerty_telegram.sort(key=lambda x: (x[0], x[1]))
    if not alerty_telegram:
        wiadomosc_telegram += "⚪ Rynek spokojny — brak wyraźnych sygnałów.\n"
    else:
        for _, _, spolka, grupa, dg, decyzja, powody, conf in alerty_telegram:
            pref = "💼 " if grupa == "💼 MÓJ PORTFEL" else ""
            wiadomosc_telegram += f"{pref}[{spolka}] <b>{dg.get('Cena')}</b>\n👉 {decyzja}\n"
            for p in powody: wiadomosc_telegram += f"  {p}\n"
            if conf >= 65:
                wiadomosc_telegram += f"🛡️ SL: {dg.get('Stop_Loss')} | TP1: {dg.get('Take_Profit_1')} | {dg.get('Radar_Ryzyka')}\n"
            wiadomosc_telegram += "\n"

    df_podsumowanie = pd.DataFrame(lista_podsumowania)
    if not df_podsumowanie.empty:
        df_podsumowanie = df_podsumowanie.sort_values(
            by="Confidence Score", ascending=False, na_position="last"
        )
        df_podsumowanie["Confidence Score"] = df_podsumowanie["Confidence Score"].apply(
            lambda v: int(v) if pd.notna(v) else "BRAK"
        )

    # 2. Tworzenie Zakładek Szczegółowych i Zapis z Kolorowaniem, Autofilterem i Auto-szerokością
    data_raportu = datetime.now().strftime('%Y-%m-%d_%H-%M')
    nazwa_pliku = f"Raport_{args.profil}_{data_raportu}.xlsx"
    
    with pd.ExcelWriter(nazwa_pliku, engine='openpyxl') as writer:
        df_podsumowanie.to_excel(writer, sheet_name="🌟 PODSUMOWANIE", index=False)
        
        for interwal in interwaly_profilu.keys():
            dane_zakladki = []
            for spolka, info in wyniki_wszystkie.items():
                if interwal in info["Dane"]:
                    wiersz = {"Grupa": info["Grupa"], "Symbol": spolka}
                    wiersz.update(info["Dane"][interwal])
                    dane_zakladki.append(wiersz)
            if dane_zakladki:
                pd.DataFrame(dane_zakladki).to_excel(writer, sheet_name=f"Szczegóły_{interwal}", index=False)

        if lista_brakow:
            pd.DataFrame(lista_brakow).to_excel(writer, sheet_name="⚫ BRAK DANYCH", index=False)
        
        from openpyxl.styles import PatternFill, Font

        KOL = {
            "🔥": ("00B050", "FFFFFF"),  # ciemny zielony
            "🟢": ("C6EFCE", "276221"),  # jasny zielony
            "🔴": ("FFC7CE", "9C0006"),  # jasny czerwony
            "🚨": ("FF4444", "FFFFFF"),  # mocny czerwony
            "🟡": ("FFEB9C", "9C6500"),  # żółty
            "⚪": ("F5F5F5", "666666"),  # szary
            "⚫": ("DDDDDD", "888888"),  # ciemno-szary (brak danych)
        }
        naglowek_fill = PatternFill("solid", fgColor="1F4E78")
        naglowek_font = Font(bold=True, color="FFFFFF")

        # Kolorowanie wierszy w PODSUMOWANIU
        ws_sum = writer.sheets.get("🌟 PODSUMOWANIE")
        if ws_sum and ws_sum.max_row >= 2:
            naglowki = [cell.value for cell in ws_sum[1]]
            idx_rek = naglowki.index("REKOMENDACJA") if "REKOMENDACJA" in naglowki else 3
            idx_grupa = naglowki.index("Grupa") if "Grupa" in naglowki else 0
            idx_sym = naglowki.index("Symbol") if "Symbol" in naglowki else 1

            for row in ws_sum.iter_rows(min_row=2, max_row=ws_sum.max_row):
                val = str(row[idx_rek].value or "")
                jest_portfel = str(row[idx_grupa].value or "") == "💼 MÓJ PORTFEL"
                for ik, (bg, fg) in KOL.items():
                    if ik in val:
                        fill = PatternFill("solid", fgColor=bg)
                        for cell in row:
                            cell.fill = fill
                            if ik in ("🔥", "🚨"):
                                cell.font = Font(color=fg)
                        if ik in ("🔥", "🚨", "🟢", "🔴"):
                            row[idx_rek].font = Font(bold=True, color=fg)
                        if jest_portfel:
                            row[idx_grupa].font = Font(bold=True, color=fg if ik in ("🔥", "🚨") else "000000")
                            row[idx_sym].font = Font(bold=True, color=fg if ik in ("🔥", "🚨") else "000000")
                        break

        # Nagłówek, zamrożenie wiersza, autofiltr i auto-szerokość we wszystkich arkuszach
        for nazwa_arkusza, arkusz in writer.sheets.items():
            if arkusz.max_row >= 1 and arkusz.max_column >= 1:
                for cell in arkusz[1]:
                    cell.fill = naglowek_fill
                    cell.font = naglowek_font
                arkusz.row_dimensions[1].height = 22
                arkusz.freeze_panes = "A2"
                arkusz.auto_filter.ref = arkusz.dimensions

            for col in arkusz.columns:
                max_length = 0
                kolumna_literowa = col[0].column_letter
                for cell in col:
                    try:
                        if cell.value is not None and len(str(cell.value)) > max_length:
                            max_length = len(str(cell.value))
                    except:
                        pass
                dopasowana_szerokosc = min((max_length + 4), 50)
                arkusz.column_dimensions[kolumna_literowa].width = dopasowana_szerokosc

    wyslij_telegram(wiadomosc_telegram, nazwa_pliku)
