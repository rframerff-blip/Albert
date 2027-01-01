"""The v1 universe. market_sources_spec.md §2. ETFs first: names point at them.

57 symbols: 10 benchmark ETFs + 47 names. DOGE is excluded.
"""

# (symbol, name, kind, category, sector_etf, illiquid, notes)
# sector_etf None means graded absolute and vs SPY only.
ETFS = [
    ("SPY", "SPDR S&P 500", "etf", "Market", None, False, None),
    ("XLK", "Technology Select Sector SPDR", "etf", "AI / high tech", None, False, None),
    ("SMH", "VanEck Semiconductor ETF", "etf", "AI / high tech: semiconductors", None, False, None),
    ("QTUM", "Defiance Quantum ETF", "etf", "AI / high tech: quantum", None, False, None),
    ("XLE", "Energy Select Sector SPDR", "etf", "Energy: oil & gas", None, False, "Gauge. No oil or gas names on the list yet."),
    ("TAN", "Invesco Solar ETF", "etf", "Energy: solar", None, False, None),
    ("XLV", "Health Care Select Sector SPDR", "etf", "Medical: broad health care", None, False, "Gauge."),
    ("XBI", "SPDR S&P Biotech ETF", "etf", "Medical: biotech", None, False, None),
    ("UFO", "Procure Space ETF", "etf", "Space", None, False, None),
    ("ITA", "iShares U.S. Aerospace & Defense", "etf", "Aerospace & defense", None, False, None),
]

NAMES = [
    ("ANT", "Anthropic", "stock", "AI / high tech", "XLK", False,
     "Claude's maker. Weigh any Claude-written commentary on ANT with that in mind."),
    ("NOW", "ServiceNow", "stock", "AI / high tech", "XLK", False, None),
    ("IBM", "IBM", "stock", "AI / high tech", "XLK", False, None),
    ("PLTR", "Palantir", "stock", "AI / high tech", "XLK", False, None),
    ("ORCL", "Oracle", "stock", "AI / high tech", "XLK", False, None),
    ("CDNS", "Cadence Design Systems", "stock", "AI / high tech", "XLK", False, None),
    ("MSFT", "Microsoft", "stock", "AI / high tech", "XLK", False, None),
    ("AAPL", "Apple", "stock", "AI / high tech", "XLK", False, None),
    ("GOOGL", "Alphabet", "stock", "AI / high tech", "XLK", False, None),
    ("META", "Meta", "stock", "AI / high tech", "XLK", False, None),
    ("AMZN", "Amazon", "stock", "AI / high tech", "XLK", False, None),
    ("CSCO", "Cisco", "stock", "AI / high tech", "XLK", False, None),
    ("TSLA", "Tesla", "stock", "AI / high tech", "XLK", False,
     "AI / high tech on the robotaxi and Optimus thesis, not autos. Graded vs XLK."),
    ("AGIX", "KraneShares AI ETF", "fund", "AI / high tech", "XLK", False,
     "Fund. No Form 4 or fundamentals signals. Price and news only."),
    ("DXYZ", "Destiny Tech100", "fund", "AI / high tech", "XLK", False,
     "Closed-end fund holding private companies. Track premium or discount to NAV. No Form 4."),
    ("LAZR", "Photonics ETF", "fund", "AI / high tech", "XLK", False,
     "A photonics ETF, not Luminar. No Form 4 or fundamentals signals."),
    ("NVDA", "Nvidia", "stock", "AI / high tech: semiconductors", "SMH", False, None),
    ("AMD", "AMD", "stock", "AI / high tech: semiconductors", "SMH", False, None),
    ("MU", "Micron", "stock", "AI / high tech: semiconductors", "SMH", False, None),
    ("INTC", "Intel", "stock", "AI / high tech: semiconductors", "SMH", False, None),
    ("STM", "STMicroelectronics", "stock", "AI / high tech: semiconductors", "SMH", False, None),
    ("SMCI", "Super Micro Computer", "stock", "AI / high tech: semiconductors", "SMH", False, None),
    ("MRVL", "Marvell Technology", "stock", "AI / high tech: semiconductors", "SMH", False, None),
    ("IONQ", "IonQ", "stock", "AI / high tech: quantum", "QTUM", False, None),
    ("QNT", "Quantinuum", "stock", "AI / high tech: quantum", "QTUM", False, None),
    ("XNDU", "Xanadu", "stock", "AI / high tech: quantum", "QTUM", True, "Thinly traded. Paper fill at the open may not be realistic."),
    ("RUN", "Sunrun", "stock", "Energy: solar", "TAN", False, None),
    ("VERA", "Vera Therapeutics", "stock", "Medical: biotech", "XBI", False, None),
    ("TGTX", "TG Therapeutics", "stock", "Medical: biotech", "XBI", False, None),
    ("ENTX", "Entera Bio", "stock", "Medical: biotech", "XBI", True, "Thinly traded."),
    ("SPCX", "SpaceX", "stock", "Space", "UFO", False, None),
    ("RKLB", "Rocket Lab", "stock", "Space", "UFO", False, None),
    ("ECHO", "EchoStar", "stock", "Space", "UFO", False, None),
    ("RTX", "RTX", "stock", "Aerospace & defense", "ITA", False, None),
    ("LMT", "Lockheed Martin", "stock", "Aerospace & defense", "ITA", False, None),
    ("QUCY", "Quantum Cyber", "stock", "Aerospace & defense", "ITA", True,
     "About $45M market cap. Defense tech; vendor sector labels are unreliable."),
    ("RIVN", "Rivian", "stock", "Other", None, False, None),
    ("LCID", "Lucid", "stock", "Other", None, False, None),
    ("F", "Ford", "stock", "Other", None, False, None),
    ("WMT", "Walmart", "stock", "Other", None, False, None),
    ("KO", "Coca-Cola", "stock", "Other", None, False, None),
    ("DIS", "Disney", "stock", "Other", None, False, None),
    ("AMC", "AMC Entertainment", "stock", "Other", None, True, "Thinly traded."),
    ("CPNG", "Coupang", "stock", "Other", None, False, None),
    ("MSCI", "MSCI", "stock", "Other", None, False, None),
    ("MSTR", "Strategy", "stock", "Other", None, False, "Formerly MicroStrategy."),
    ("DJT", "Trump Media", "stock", "Other", None, False, None),
]

INSTRUMENTS = ETFS + NAMES

# Spoken and typed names that are not the symbol and not an exact stored name.
ALIASES = {
    "spacex": "SPCX",
    "space x": "SPCX",
    "nvidia": "NVDA",
    "marvell": "MRVL",
    "google": "GOOGL",
    "alphabet": "GOOGL",
    "tesla": "TSLA",
    "anthropic": "ANT",
    "quantinuum": "QNT",
    "xanadu": "XNDU",
    "rocket lab": "RKLB",
    "rocketlab": "RKLB",
    "palantir": "PLTR",
    "chips": "SMH",
    "semis": "SMH",
    "biotech": "XBI",
    "the market": "SPY",
}

SIGNALS = [
    ("baseline_coin", "baseline", "Random direction, confidence 0.50, seeded by symbol and date."),
    ("baseline_mom20", "baseline", "Sign of the last 20 sessions' excess return. The bar every real signal must clear."),
    ("insider_cluster", "event", "Two or more insiders buying in 30 days, at least $100k, plans excluded."),
    ("event_drift", "event", "Continuation after an outsized first-session reaction to an 8-K."),
    ("shock_fade", "event", "Fade a day that moved more than twice a normal day versus the benchmark."),
    ("quality_value", "fundamental", "Monthly quintile on earnings yield, free cash flow, debt, and growth. Funds excluded."),
    ("manual", "manual", "The user's own calls, entered by hand."),
]

CHECKPOINTS = [
    ("SPCX", "Annualized net income, $B (quarterly EPS x shares x 4)", 19.0, "2026-09-30", 41.8, "2029-12-31",
     "Baseline estimated from Q3 2026 EPS $0.35 x 13.58B shares. Target = ~30%/yr growth for 3 years. "
     "Replace baseline with reported figure."),
    ("TSLA", "Texas DMV registered robotaxis (Tesla Robotaxi LLC)", 1507, "2026-11-17", 2000, "2026-12-31",
     "Target: 2,000 by year-end. Registered is not the same as operating."),
]


def counts():
    symbols = [row[0] for row in INSTRUMENTS]
    etfs = [row[0] for row in ETFS]
    names = [row[0] for row in NAMES]
    return {"symbols": len(symbols), "etfs": len(etfs), "names": len(names),
            "unique": len(set(symbols))}
