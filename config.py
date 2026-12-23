# -*- coding: utf-8 -*-
"""
Nastavení Red News bota.
Tady se ladí všechno: zdroje, klíčová slova, práh důležitosti, kalendář.
Po úpravě stačí soubor uložit (commitnout) na GitHubu – další běh už jede s novým nastavením.
"""
from urllib.parse import quote_plus

# ---------------------------------------------------------------------------
# OBECNÉ
# ---------------------------------------------------------------------------
TIMEZONE = "Europe/Prague"

# Minimální skóre, od kterého se headline pošle do Telegramu.
# Vyšší = méně zpráv, jen to největší. Doporučený rozsah 8–12.
SCORE_THRESHOLD = 10

# Denní pojistka proti zahlcení: po DAILY_SOFT_CAP zprávách za den projdou už jen zprávy se skóre
# alespoň SCORE_THRESHOLD_AFTER_CAP.
DAILY_SOFT_CAP = 6
SCORE_THRESHOLD_AFTER_CAP = 13

# AI filtr průběžných zpráv: pravidla výše vyberou kandidáty, Claude každého ohodnotí 0–10
# (jak moc pohne USD / indexy / komoditami / velkými tech akciemi) a pošlou se jen ty nejdůležitější.
# Zároveň určí 🟢 bullish / 🔴 bearish pro nejvíc dotčené aktivum a přeloží titulek.
ALERT_AI = True
ALERT_AI_MODEL = "claude-haiku-5-5"
ALERT_AI_MIN = 7               # min. hodnocení 0–10 pro odeslání
ALERT_AI_MIN_AFTER_CAP = 8     # po DAILY_SOFT_CAP zprávách za den
ALERT_FALLBACK_THRESHOLD = 14  # když AI nefunguje: přísnější práh pravidel

# Které trhy chodí průběžně a v souhrnu dne (skupinu určí AI u každé zprávy):
#   "usd" = dolar, Fed, US data, výnosy · "indices" = US100/US500 (jako jedno) a US30
#   "tech" = velké tech/AI/čipové akcie (Nvidia, AMD…) · "oil" = ropa · "commodities" = zlato, plyn… · "other"
DAILY_GROUPS = ["usd", "indices", "tech"]
# Ropa jen jednou týdně (v sobotu se souhrnem týdne): max. N nejdůležitějších zpráv
WEEKLY_OIL_MAX = 3
WEEKLY_OIL_MIN = 5             # min. hodnocení 0–10, aby se zpráva o ropě vůbec započítala
# Když AI nefunguje: zprávy o komoditách se nepošlou, pokud se zároveň netýkají USD / indexů / tech
FALLBACK_SKIP = r"\boil\b|\bcrude\b|\bBrent\b|\bWTI\b|\bOPEC\b|\btankers?\b|\bHormuz\b|\bgold\b|\bsilver\b|\bcopper\b|\bnatural gas\b|\brefiner\w*"
FALLBACK_KEEP = r"\bdollar\b|\bUSD\b|\bFed\b|\bFed's\b|\bFOMC\b|\bPowell\b|\bTreasur(y|ies)\b|\byields?\b|\bS&P\b|\bNasdaq\b|\bDow\b|\bWall Street\b|\bstocks\b"

# Neposílat články/squawky s výsledky dat (výsledek přijde jednou jako 📊 zpráva z kalendáře)
SKIP_DATA_RELEASES = True

# Zprávy starší než tohle se ignorují (hodiny).
MAX_AGE_HOURS = 3

# Kolik headlinů max poslat v jednom běhu jako samostatné zprávy.
# Když jich je víc, spojí se do jedné souhrnné zprávy (ochrana proti spamu).
MAX_SEPARATE_MESSAGES_PER_RUN = 3

# Podobnost titulků (0–1), nad kterou se zpráva bere jako duplikát už poslané.
DUPLICATE_SIMILARITY = 0.55
DUPLICATE_WINDOW_HOURS = 8

# Tichý režim: v těchto hodinách (místní čas) chodí zprávy bez zvuku.
# None = vypnuto. Příklad: (0, 7) = od půlnoci do 7:00 potichu.
QUIET_HOURS = None

# Zobrazovat náhled odkazu pod zprávou?
LINK_PREVIEW = False

# Překlad headlinů (bezplatný Google Translate, záloha MyMemory).
# None = posílat anglicky. Při chybě překladu se pošle originál.
TRANSLATE_TO = "cs"
# Přidat pod český překlad i původní anglický titulek (malým písmem)?
SHOW_ORIGINAL = False

# ---------------------------------------------------------------------------
# ZDROJE HEADLINŮ
# trust = bonus ke skóre za důvěryhodnost zdroje
# ---------------------------------------------------------------------------
_TOP_SITES = "(site:reuters.com OR site:bloomberg.com OR site:wsj.com OR site:ft.com OR site:cnbc.com OR site:apnews.com)"


def _gnews(query):
    q = quote_plus(f"{query} {_TOP_SITES} when:2h")
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"


def gnews_range(query, after, before, all_sites=False):
    """Google News za konkrétní období (after/before = 'YYYY-MM-DD')."""
    sites = "" if all_sites else f" {_TOP_SITES}"
    q = quote_plus(f"{query}{sites} after:{after} before:{before}")
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"


def _gnews_all(query):
    """Google News ze všech webů (Benzinga, Barron's, MarketWatch…) – víc šumu, filtruje AI."""
    q = quote_plus(f"{query} when:2h")
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"


# čipové firmy + katalyzátor (široký dotaz bez katalyzátoru vrací hlavně šum a důležité zprávy v něm zapadnou)
_TECH_ALL_Q = ('(Nvidia OR AMD OR Broadcom OR Micron OR TSMC) (stake OR probe OR ban OR investigation OR export '
               'OR charges OR tariff OR SEC OR DOJ OR government OR Trump OR Washington)')

SOURCES = [
    # Rychlé "squawk" headliny – hlavní zdroj breaking zpráv a výsledků dat
    {"name": "FinancialJuice", "url": "https://www.financialjuice.com/feed.ashx?xy=rss", "trust": 1},
    {"name": "investingLive", "url": "https://investinglive.com/feed/news", "trust": 1},
    # Oficiální zdroje centrálních bank
    {"name": "Federal Reserve", "url": "https://www.federalreserve.gov/feeds/press_all.xml", "trust": 3},
    {"name": "ECB", "url": "https://www.ecb.europa.eu/rss/press.html", "trust": 2},
    # Trumpovy příspěvky z Truth Social (archiv trumpstruth.org) – projdou jen ty o trzích
    {"name": "Trump (Truth Social)", "url": "https://trumpstruth.org/feed", "trust": 0, "trump": True},
    # Google News filtrovaný jen na top agentury (Reuters, Bloomberg, WSJ, FT, CNBC, AP)
    {"name": "GN Centrální banky", "url": _gnews('(Fed OR FOMC OR Powell OR "rate cut" OR "rate hike" OR ECB OR "Bank of Japan")'), "query": '(Fed OR FOMC OR Powell OR "rate cut" OR "rate hike" OR ECB OR "Bank of Japan")', "trust": 0, "google": True},
    {"name": "GN Makro data", "url": _gnews('(CPI OR inflation OR payrolls OR "jobs report" OR GDP OR PCE OR "retail sales")'), "query": '(CPI OR inflation OR payrolls OR "jobs report" OR GDP OR PCE OR "retail sales")', "trust": 0, "google": True},
    {"name": "GN Komodity", "url": _gnews('(oil OR crude OR OPEC OR gold OR Brent)'), "query": '(oil OR crude OR OPEC OR gold OR Brent)', "trust": 0, "google": True},
    {"name": "GN Trhy & geopolitika", "url": _gnews('(tariffs OR sanctions OR "Treasury yields" OR "dollar" OR "Wall Street" OR selloff)'), "query": '(tariffs OR sanctions OR "Treasury yields" OR "dollar" OR "Wall Street" OR selloff)', "trust": 0, "google": True},
    # Velké tech / AI firmy (hýbou Nasdaqem a S&P 500) – projdou jen zprávy s katalyzátorem, viz COMPANY_WATCH
    # Šifrování a kyberbezpečnost (prolomení RSA, kvantové počítače, útoky na banky a burzy)
    {"name": "GN Šifrování & kyber", "url": _gnews('(encryption OR RSA OR cryptography OR cryptographers OR "post-quantum" OR "quantum computer" OR cyberattack OR hackers)'), "query": '(encryption OR RSA OR cryptography OR cryptographers OR "post-quantum" OR "quantum computer" OR cyberattack OR hackers)', "trust": 0, "google": True},
    # Čipové akcie ze VŠECH webů, jen s katalyzátorem – i spekulace (např. Benzinga: vláda chce podíl v Nvidii)
    {"name": "GN Tech (všechny weby)", "url": _gnews_all(_TECH_ALL_Q), "query": _TECH_ALL_Q, "split": False, "all_sites": True, "trust": 0, "google": True},
    {"name": "GN Tech & AI", "url": _gnews('(Nvidia OR Apple OR Microsoft OR Alphabet OR Google OR Amazon OR Meta OR Tesla OR Broadcom OR AMD OR TSMC OR OpenAI OR Anthropic)'), "query": '(Nvidia OR Apple OR Microsoft OR Alphabet OR Google OR Amazon OR Meta OR Tesla OR Broadcom OR AMD OR TSMC OR OpenAI OR Anthropic)', "trust": 0, "google": True},
]

# Bonus za původního vydavatele (u Google News se pozná z tagu <source>)
PUBLISHER_TRUST = {
    "reuters": 2,
    "bloomberg": 2,
    "the wall street journal": 2,
    "wsj": 2,
    "financial times": 2,
    "associated press": 1,
    "ap news": 1,
    "cnbc": 1,
}

# ---------------------------------------------------------------------------
# SKÓROVÁNÍ – klíčová slova (regex, bez ohledu na velikost písmen)
# ---------------------------------------------------------------------------
# Tyto vzory pošlou zprávu VŽDY (skóre 99) – zásadní události.
MUST_SEND = [
    r"\bFOMC statement\b",
    r"(^|: )(the )?Fed(eral Reserve)? (raises|cuts|hikes|lowers|holds|leaves|keeps)\b.*\brates?\b",
    r"\bFed(eral Reserve)? (decision|rate decision)\b",
    r"\bemergency (rate )?(cut|hike|meeting)\b",
    r"\bECB (raises|cuts|hikes|lowers|holds|leaves|keeps)\b",
    r"\bmonetary policy decisions?\b",
    # (rozhodnutí OPEC+ už ne – ropa chodí jen v sobotním výběru)
    r"\bTrump\b.*\b(announces?|imposes?|slaps?|raises?|hikes?|threatens?|orders?)\b.*\btariffs?\b",
    r"\b\d{2,3}\s?(%|percent) tariffs?\b",
]

# (váha, [vzory]) – každý zasažený vzor přidá váhu, max. 2× váha za skupinu
KEYWORD_GROUPS = [
    # Tier A – zásadní pro USD / indexy / komodity
    (6, [
        r"\bFOMC\b", r"\bFederal Open Market Committee\b", r"\bPowell\b",
        r"\brate (cut|hike)s?\b", r"\b(cut|hike|raise|lower)s? (interest )?rates\b", r"\bbasis points?\b|\b\d{2,3} ?bps?\b",
        r"\bnon-?farm\b", r"\bpayrolls?\b", r"\bCPI\b", r"\bcore PCE\b", r"\bPCE\b",
        r"\b(consumer|producer|wholesale|import) prices\b|\bjobs report\b|\bjob growth\b",
        r"\bOPEC\+?\b", r"\btariffs?\b", r"\bsanctions?\b", r"\bintervention\b",
        r"\bdowngrades?\b", r"\bdefault\b", r"\bgovernment shutdown\b",
        r"\binvasion\b|\binvades\b", r"\bmissiles?\b|\bairstrikes?\b", r"\bceasefire\b",
        r"\bStrait of Hormuz\b", r"\bnuclear\b",
        # Námořní doprava / útoky (ropa, Hormuz, Rudé moře)
        # tanker/loď jen v souvislosti s ropou nebo konfliktem (ne nehody říčních lodí apod.)
        r"^(?=.*\b(Hormuz|Red Sea|Iran\w*|IRGC|Houthis?|oil|crude|attack\w*|mines?|strikes?|struck|seiz\w*|UKMTO|Gulf|Oman\w*|navy|fire|explosion)\b).*\b(tankers?|vessels?)\b|\bUKMTO\b|\bRed Sea\b",
        # „mine“ jen jako námořní mina, ne důl / těžařská firma
        r"\battack(s|ed)?\b|\b(sea|naval) mines?\b|\bhit(s|ting)? (a |another )?mines?\b|\bmines? (in|near|off|east|west|north|south)\b|\bmin(ed|ing) (the )?(strait|waters|sea)\b|\bexplosions?\b|\bdrone strikes?\b|\bseiz(e|ed|es|ure)\b",
    ]),
    # Tier B – důležitá makro data a centrální banky
    (4, [
        r"\bGDP\b", r"\bretail sales\b", r"\bISM\b", r"\bPMI\b", r"\bjobless claims\b",
        r"\bJOLTS\b", r"\bPPI\b", r"\binflation\b", r"\bunemployment rate\b",
        r"\bECB\b", r"\bLagarde\b", r"\bBOJ\b|\bBank of Japan\b", r"\bUeda\b",
        r"\bPBOC\b", r"\bBOE\b|\bBank of England\b", r"\bSNB\b",
        # Fed speakers – jeden vzor, aby se samotné jméno nepočítalo dvakrát
        r"\bFed's\b|\bFed (chair|governor|president)\b|\bWaller\b|\bJefferson\b|\bBowman\b|\bBarr\b|\bLogan\b|\bDaly\b|\bGoolsbee\b|\bHammack\b|\bMusalem\b|\bKashkari\b|\bSchmid\b|\bMiran\b|\bBostic\b|\bHarker\b",
        r"\bTreasury (yields?|auction|refunding)\b", r"\bBessent\b",
        r"\bEIA\b.*\b(crude|inventor)", r"\bcrude (oil )?inventor(y|ies)\b",
    ]),
    # Tier C – aktiva (samo o sobě nestačí, ale přidá)
    (2, [
        r"\bdollar\b|\bDXY\b|\bUSD\b|\bgreenback\b",
        r"\bS&P\b|\bS&P 500\b|\bNasdaq\b|\bDow\b|\bRussell\b|\bVIX\b|\bWall Street\b|\bstocks?\b|\bequities\b",
        r"\boil\b|\bcrude\b|\bBrent\b|\bWTI\b|\bgold\b|\bsilver\b|\bcopper\b|\bnatural gas\b",
        r"\byields?\b|\b10-year\b|\bTreasur(y|ies)\b|\bbonds?\b",
        r"\byuan\b|\byen\b|\beuro\b",
    ]),
    # Signály "pohybu" / breaking
    (3, [
        r"\bbreaking\b", r"\burgent\b", r"\bflash\b", r"\bjust in\b",
        r"\bplunges?\b|\bplummets?\b|\bsoars?\b|\bsurges?\b|\bcrash(es)?\b|\btumbles?\b|\bspikes?\b",
        r"\brecord (high|low)\b", r"\bhighest since\b|\blowest since\b",
        r"\bhalt(s|ed)?\b", r"\bunexpected(ly)?\b|\bsurprise\b",
    ]),
    # Směr měnové politiky (v kombinaci s Fedem/ECB apod.)
    (3, [r"\bcuts?\b|\bhikes?\b|\beasing\b|\btightening\b|\bhawkish\b|\bdovish\b|\bpause\b"]),
    # Trump/Bílý dům – samo slabé, v kombinaci s tarify/Fedem silné
    (2, [r"\bTrump\b", r"\bWhite House\b", r"\bXi\b|\bBeijing\b", r"\bPutin\b|\bKremlin\b"]),
    # Šifrování / kyberbezpečnost – prolomení RSA nebo šifrování by zasáhlo banky, platby i bitcoin
    (6, [
        r"\bRSA(-\d+)?\b(?!.*\b(insurance|insurer)\b)|\bQ-Day\b|\bpost-quantum\b|\bcryptograph\w*",
        r"\b(encryption|encrypted|cipher)\b.*\b(crack|broke|broken|break|breach|compromis|vulnerab|flaw)\w*|\b(crack|broke|broken|break|breach)\w*\b.*\bencryption\b|\bquantum\b.*\b(encryption|crack|break)\w*",
        r"\bcyber ?attack\w*\b.*\b(bank|exchange|Treasury|Fed|payment|SWIFT|clearing|Nasdaq|NYSE|CME)\w*|\b(bank|exchange|SWIFT|Nasdaq|NYSE|CME)\w*\b.*\b(hack(ed|ers)?|cyber ?attack\w*|ransomware)\b",
    ]),
    # Bezpečnostní úřady (samy nestačí)
    (3, [r"\bBSI\b|\bNSA\b|\bGCHQ\b|\bCISA\b|\bNIST\b|\bcybersecurity agency\b|\bintelligence (agencies|services)\b"]),
    # Blízký východ (ropa)
    (3, [r"\bIran\b|\bIsrael\b|\bHouthis?\b|\bSaudi\b"]),
]

# Zpráva projde jen když se týká USA / dolaru / US indexů / komodit (ostatní měny jen v sobotním souhrnu).
# None = vypnout tento filtr.
REQUIRE_RELEVANCE = (
    r"(?-i:\bUS\b|\bU\.S\.)|\bUnited States\b|\bAmerica(n)?\b|\bFed\b|\bFed's\b|\bFOMC\b|\bFederal Reserve\b"
    r"|\bPowell\b|\bWarsh\b|\bTreasur(y|ies)\b|\bBessent\b|\bTrump\b|\bWhite House\b|\bWashington\b"
    r"|\bCongress\b|\bSenate\b|\bdollar\b|\bDXY\b|\bgreenback\b|\bWall Street\b|\bS&P\b|\bNasdaq\b"
    r"|\bDow\b|\bVIX\b|\bnon-?farm\b|\bPCE\b|\bISM\b|\bjobless claims\b"
    r"|\boil\b|\bcrude\b|\bBrent\b|\bWTI\b|\bOPEC\b|\bgold\b|\bsilver\b|\bcopper\b|\bnatural gas\b"
    r"|\bEIA\b|\bHormuz\b|\btankers?\b|\bIran\b|\bRed Sea\b|\btariffs?\b|\bWaller\b|\bJefferson\b"
    r"|\bBowman\b|\bBarr\b|\bLogan\b|\bDaly\b|\bGoolsbee\b|\bHammack\b|\bMusalem\b|\bKashkari\b"
    r"|\bSchmid\b|\bMiran\b|\bBostic\b|\bHarker\b|\bWilliams\b|\bCollins\b"
)

# ---------------------------------------------------------------------------
# VELKÉ TECH / AI FIRMY – hýbou Nasdaqem a S&P 500 (Nvidia sama je ~8 % S&P 500)
# Samotná zmínka firmy dá jen "weight" bodů (nestačí). Projde, až když titulek
# obsahuje i katalyzátor: vyšetřování, CEO, výsledky, čipy do Číny, velký pohyb akcie…
# ---------------------------------------------------------------------------
COMPANY_WATCH = {
    "weight": 4,
    "companies": [
        ("Nvidia", r"\bNvidia\b|\bNVDA\b|\bJensen Huang\b|\bHuang\b"),
        ("Apple", r"\bApple\b|\bAAPL\b|\bTim Cook\b"),
        ("Microsoft", r"\bMicrosoft\b|\bMSFT\b|\bNadella\b"),
        ("Alphabet", r"\bAlphabet\b|\bGoogle\b|\bGOOGL?\b|\bPichai\b|\bDeepMind\b"),
        ("Amazon", r"\bAmazon\b|\bAMZN\b|\bAWS\b|\bJassy\b"),
        ("Meta", r"\bMeta\b|\bZuckerberg\b"),
        ("Tesla", r"\bTesla\b|\bTSLA\b"),
        ("Broadcom", r"\bBroadcom\b|\bAVGO\b"),
        ("AMD", r"\bAMD\b|\bAdvanced Micro\b|\bLisa Su\b"),
        ("TSMC", r"\bTSMC\b|\bTaiwan Semiconductor\b"),
        ("Micron", r"\bMicron\b"),
        ("ASML", r"\bASML\b"),
        ("Oracle", r"\bOracle\b"),
        ("Palantir", r"\bPalantir\b"),
        ("CoreWeave", r"\bCoreWeave\b"),
        ("OpenAI", r"\bOpenAI\b|\bAltman\b"),
        ("Anthropic", r"\bAnthropic\b"),
    ],
    # (váha, [vzory]) – počítají se JEN když titulek zmiňuje některou firmu výše
    "groups": [
        # silné katalyzátory
        (5, [
            # úřad + úkon se počítají zvlášť („SEC vyšetřuje účetnictví“ = 2 katalyzátory)
            r"\bSEC\b|\bDOJ\b|\bJustice Department\b|\bFTC\b|\bantitrust\b|\bregulators?\b|\battorney general\b",
            r"\bsubpoena\w*|\bprob(e|es|ed|ing)\b|\binvestigat\w*|\bscrutiny\b|\bfraud\b|\baccounting\b|\bindict\w*|\bcharged\b",
            r"\bexport (controls?|curbs?|rules?|bans?|licen[cs]es?)\b|\bchips?\b.*\bChin(a|ese)\b|\bChin(a|ese)\b.*\bchips?\b|\bsmuggl\w*|\bHuawei\b",
            r"\b(CEO|chief executive|CFO)\b.*\b(resign|steps? down|ousted|fired|depart|exit|leav|quit|replac|successor|interim|reinstat|return)\w*|\b(new|interim|former|ex-) ?(CEO|chief executive|boss)\b|\bresign\w*|\bsteps? down\b|\bousted\b|\bdeparture\b|\brehir\w*|\breinstat\w*",
            r"\bearnings\b|\bresults\b|\bguidance\b|\boutlook\b|\bforecast\w*\b|\brevenue\b|\bquarterly\b|\bprofit warning\b|\bbeats?\b.*\bestimates\b|\bmiss(es|ed)?\b.*\bestimates\b",
            r"\b(government|U\.?S\.?|Washington|Trump|White House|administration|federal|Commerce)\b.*\b(stake|equity|shareholder|ownership|nationaliz\w*)\b|\b(stake|equity|shareholder)\b.*\b(government|Washington|Trump|administration)\b",
            r"\bshort[- ]?sellers?\b|\bhalt(s|ed)?\b|\bdelist\w*|\bdebut\b|\bmarket (value|cap\w*)\b|\$\d+(\.\d+)? ?(billion|trillion|bn|tn)\b.*\b(wiped|erased|lost|shed)\b",
        ]),
        # velký pohyb akcie (≥ 5 %)
        (4, [r"\b([5-9]|[1-9]\d)(\.\d+)?\s?(%|percent\b)"]),
        # pohyb akcie
        (3, [r"\bshares\b.*\b(fall|fell|slide|slid|drop|sink|sank|slump|tumble|plunge|jump|rise|rose|rall|surge|soar|climb|gain|retreat|tank|dive|down|up)\w*|\b(falls|slides|drops|sinks|slumps|tumbles|plunges|jumps|surges|soars|retreats|rallies|stumbles?|tanks?|dives?|craters?|sell-?off|rout)\b"]),
        # slabé – samy nestačí
        (2, [r"\bChin(a|ese)\b|\blawsuits?\b|\bsues?\b|\bsued\b|\bboard\b|\bacqui(re|res|red|sition)\b|\bmerger\b|\bstake\b|\bbuyback\b|\blayoffs?\b"]),
    ],
    # Po odeslání zprávy o firmě dalších N hodin nic dalšího o ní (různé agentury
    # píšou o tomtéž příběhu jinými slovy). Zprávy se skóre 99 projdou vždy.
    "cooldown_hours": 1.5,
}
REQUIRE_RELEVANCE += "|" + "|".join(p for _n, p in COMPANY_WATCH["companies"])
# šifrování / kyber útoky na finanční systém projdou filtrem relevance
SECURITY_PATTERN = (r"\bRSA-?\d*\b|\bQ-Day\b|\bpost-quantum\b|\bcryptograph\w*|\bencryption\b|\bencrypted\b"
                    r"|\bquantum comput\w*|\bcyber ?attack\w*|\bransomware\b|\bhack(ed|ers)\b")
REQUIRE_RELEVANCE += "|" + SECURITY_PATTERN

# Headline s výsledkem dat ("US CPI 3.1% vs 3.0% expected")
DATA_RELEASE_PATTERN = r"(\bactual\b|\bvs\.?\b|\bversus\b).*(\bexp(ected)?\b|\best(imate)?\b|\bforecast\b|\bconsensus\b|\bprior\b|\bprev(ious)?\b)"
DATA_RELEASE_BONUS = 3

# Bonus pro Trumpovy příspěvky z Truth Social (pošlou se jen ty, které obsahují tržní témata)
TRUMP_BONUS = 4
# Bonus, když headline odpovídá červené události z kalendáře (±60 min od vydání)
CALENDAR_MATCH_BONUS = 5

# Tyto vzory skóre výrazně sníží (šum, analýzy, reklama, krypto…)
NEGATIVE_PATTERNS = [
    r"\bpreview\b", r"\bweek ahead\b", r"\bwhat to (watch|expect)\b", r"\bopinion\b", r"\bcolumn\b",
    r"\bpodcast\b", r"\bvideo\b", r"^inside\b", r"\bDealBook\b", r"\bfact check\b", r"\bcall sheet\b", r",\s*More$", r"^AI Weekly\b", r"\bwatch:\b", r"^watch\b", r"\| (Closing Bell|The Close|Bloomberg)\b", r"\bsponsored\b", r"\bbrokers?\b", r"\bwrap\b",
    r"\brecap\b", r"\bexplainer\b", r"\bnewsletter\b", r"\btechnical analysis\b", r"\btradeCompass\b",
    r"\bbitcoin\b|\bcrypto\b|\bethereum\b", r"\bhow to\b", r"\bcertified\b", r"\bIPO\b",
    r"\bstocks? to (buy|watch)\b", r"\bdividend\b", r"\bmortgage rates? today\b",
    r"\benforcement action\b", r"\bterminat(es|ion) of enforcement\b", r"\bcommunity reinvestment\b",
    r"\bapplication\b", r"\bjob opening\b",
]
NEGATIVE_PENALTY = 12
# Penalizace „bitcoin/crypto“ neplatí, když jde o prolomení šifrování (to by zasáhlo právě bitcoin)
NEGATIVE_EXEMPT = r"\bRSA-?\d*\b|\bQ-Day\b|\bpost-quantum\b|\bcryptograph\w*|\b(encryption|quantum)\b.*\b(crack|broke|broken|break|breach)\w*"

# Pokračující témata: po odeslání zprávy na téma dalších N hodin nic dalšího k tématu
# (kromě MUST_SEND). Agentury o jednom příběhu píšou pořád nové titulky, slovní
# deduplikace je nepozná. (název, regex, hodin)
TOPIC_COOLDOWNS = [
    ("Šifrování / RSA", r"\bRSA-?\d*\b|\bQ-Day\b|\bpost-quantum\b|\bcryptograph\w*|\bencryption\b", 2),
    ("Hormuz / tankery / Rudé moře",
     r"\bHormuz\b|\btankers?\b|\bvessels?\b|\bUKMTO\b|\bRed Sea\b|\bHouthis?\b|\b(sea|naval) mines?\b|\bhit(s|ting)? (a |another )?mines?\b",
     12),
]

# ---------------------------------------------------------------------------
# ŠTÍTKY AKTIV v Telegram zprávě
# ---------------------------------------------------------------------------
ASSET_TAGS = [
    ("💵 USD", r"\bdollar\b|\bDXY\b|\bUSD\b|\bFed\b|\bFOMC\b|\bPowell\b|\bTreasur|\byields?\b|(?-i:\bUS\b)|\bCPI\b|\bpayrolls?\b|\bPCE\b|\bnon-?farm\b"),
    ("📈 Indexy", r"\bS&P\b|\bNasdaq\b|\bDow\b|\bstocks?\b|\bequit|\bWall Street\b|\bindex\b|\bindices\b|\bVIX\b|\bDAX\b|\bNikkei\b"),
    ("🛢 Komodity", r"\boil\b|\bcrude\b|\bBrent\b|\bWTI\b|\bOPEC\b|\bgold\b|\bsilver\b|\bcopper\b|\bnatural gas\b|\bEIA\b"),
    ("💻 Tech/AI", "|".join(p for _n, p in COMPANY_WATCH["companies"])),
    ("🔐 Šifrování/kyber", SECURITY_PATTERN),
]

# ---------------------------------------------------------------------------
# EKONOMICKÝ KALENDÁŘ (ForexFactory – červené události)
# ---------------------------------------------------------------------------
CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
CALENDAR_REFRESH_MINUTES = 60  # feed má limit na počet stažení, nestahovat častěji

# Měny, jejichž červené události chceš (USD + hlavní složky DXY + Čína)
# – denní přehledy, upozornění a výsledky: jen DAILY_CURRENCIES
# – sobotní souhrn: všechny CALENDAR_CURRENCIES
CALENDAR_CURRENCIES = ["USD", "EUR", "JPY", "CNY"]
DAILY_CURRENCIES = ["USD"]
# Po zveřejnění červené události poslat výsledek (skutečnost vs. odhad)
SEND_RESULTS = True
CALENDAR_IMPACTS = ["High"]
# Události, které chceš vždy, i když nejsou červené (regex na název)
CALENDAR_ALWAYS = [r"Crude Oil Inventories", r"OPEC"]

# Svátky / bank holidays (banky zavřené = nižší likvidita) – pro tyto měny
HOLIDAY_CURRENCIES = ["USD", "EUR", "GBP", "JPY", "CNY", "CHF", "CAD", "AUD"]

# Vzhled bota v Telegramu (nastaví se ručně workflow „Nastavit vzhled bota“)
BOT_NAME = "📰 Red News"
BOT_AVATAR = "assets/avatar.jpg"   # zdroj obrázku: assets/avatar.swift

# Ranní přehled dne (místní čas). None = vypnuto.
DAILY_SUMMARY_HOUR = 7
# Večerní přehled – události na zítřek (místní čas). None = vypnuto.
EVENING_SUMMARY_HOUR = 20
# Ve večerním přehledu (po–pá) i denní výsledky všech aktiv z MARKETS
EVENING_MARKETS = True
# V pondělí přidat do ranního přehledu výhled celého týdne
WEEKLY_OUTLOOK_ON_MONDAY = True

# Upozornění X minut před událostí
REMIND_MINUTES_BEFORE = 15

# ---------------------------------------------------------------------------
# TÝDENNÍ SOUHRN (sobota)
# ---------------------------------------------------------------------------
WEEKLY_REPORT = True
WEEKLY_REPORT_WEEKDAY = 5   # 0 = pondělí … 5 = sobota
WEEKLY_REPORT_HOUR = 9      # místní čas

# AI komentář přes Claude API – použije se jen když je v GitHub Secrets ANTHROPIC_API_KEY.
# Bez klíče přijdou jen čísla + hlavní zprávy týdne ke každému aktivu.
WEEKLY_AI_MODEL = "claude-sonnet-5-5"

# Pro souhrn se navíc dohledají titulky top agentur za celý týden (i to, co bot přes týden nezachytil)
WEEKLY_NEWS_QUERIES = [
    '(Fed OR FOMC OR Powell OR "rate cut" OR "rate hike" OR ECB OR "Bank of Japan")',
    '(CPI OR PPI OR inflation OR payrolls OR "jobs report" OR GDP OR PCE OR "retail sales")',
    '(oil OR crude OR OPEC OR gold OR Brent OR copper OR "natural gas")',
    '(tariffs OR sanctions OR "Treasury yields" OR dollar OR "Wall Street" OR stocks)',
    '(Nvidia OR Apple OR Microsoft OR Alphabet OR Amazon OR Meta OR Tesla OR Broadcom OR AMD OR TSMC OR OpenAI OR Anthropic)',
    '(encryption OR RSA OR cryptography OR "post-quantum" OR cyberattack)',
]

# Sledovaná aktiva: (skupina, [(název, Yahoo symbol, Stooq symbol, typ)])
# typ "price" = změna v %, "yield" = výnos, změna v bazických bodech
MARKETS = [
    ("💵 Dolar", [
        ("DXY", "DX-Y.NYB", "dx.f", "price"),
        ("EUR/USD", "EURUSD=X", "eurusd", "price"),
        ("USD/JPY", "JPY=X", "usdjpy", "price"),
        ("US 10Y výnos", "^TNX", "10yusy.b", "yield"),
    ]),
    ("📈 Indexy", [
        ("S&P 500", "^GSPC", "^spx", "price"),
        ("Nasdaq 100", "^NDX", "^ndx", "price"),
        ("Dow Jones", "^DJI", "^dji", "price"),
        ("DAX", "^GDAXI", "^dax", "price"),
    ]),
    ("🛢 Komodity", [
        ("Ropa WTI", "CL=F", "cl.f", "price"),
        ("Ropa Brent", "BZ=F", "cb.f", "price"),
        ("Zlato", "GC=F", "gc.f", "price"),
        ("Stříbro", "SI=F", "si.f", "price"),
        ("Měď", "HG=F", "hg.f", "price"),
        ("Zemní plyn", "NG=F", "ng.f", "price"),
    ]),
]

# Blok „💰 Kolik $ přibylo / ubylo“ (odhad změny hodnoty trhu v dolarech)
# Ráno (v DAILY_SUMMARY_HOUR) přijde samostatně za předchozí obchodní den, s konečnými čísly.
MARKET_VALUE_MORNING = True
MARKET_VALUE_MORNING_DAYS = [1, 2, 3, 4, 5]  # 0 = pondělí … út–so = za po–pá
MARKET_VALUE_EVENING = True  # ve 20:00 (po–pá) samostatná zpráva 💰 za dnešek, průběžná čísla
# název aktiva (jako v MARKETS): (typ, hodnota, započítat do součtu, poznámka)
#   "cap" = tržní kapitalizace indexu v USD → změna = kapitalizace × denní změna %
#           (přibližné hodnoty k 11/2026, stačí jednou za čas aktualizovat)
#   "qty" = množství komodity v jednotkách ceny → změna = množství × změna ceny
#           (počítá se z aktuální ceny, aktualizovat není potřeba)
# Nasdaq 100 a Dow jsou z velké části uvnitř S&P 500 → do součtu se nepočítají.
# Ropa WTI chybí záměrně, aby se ropa nepočítala dvakrát (bere se Brent).
MARKET_VALUE = {
    "S&P 500":    ("cap", 70e12, True, ""),
    "Nasdaq 100": ("cap", 40e12, False, "v S&P"),
    "Dow Jones":  ("cap", 19e12, False, "v S&P"),
    "Zlato":      ("qty", 7.21e9, True, "zásoby"),         # trojské unce (WGC: ~224 200 t)
    "Stříbro":    ("qty", 56e9, True, "zásoby"),           # trojské unce (~1,75 mil. t)
    "Ropa Brent": ("qty", 38.3e9, True, "roční produkce"),  # barely (~105 mil. barelů/den)
    "Měď":        ("qty", 50.7e9, True, "roční produkce"),  # libry (~23 mil. t/rok)
    "Zemní plyn": ("qty", 39e9, True, "roční produkce USA"),  # MMBtu (Henry Hub ~ US produkce)
}

# ---------------------------------------------------------------------------
# 🧭 RANNÍ BIAS PRO INDEXY (po–pá) – samostatná zpráva: 🟢/🔴 + síla 0–10
# Zdroje: futures od včerejší US uzavírky, Asie, dolar / výnosy / VIX, after-hours velkých
# tech firem, zprávy přes noc, dnešní kalendář a trend. Verdikt dělá AI (MORNING_BIAS_MODEL).
# Večer v souhrnu dne přijde porovnání se skutečností, v sobotu úspěšnost za týden.
# ---------------------------------------------------------------------------
MORNING_BIAS = True
MORNING_BIAS_HOUR = 8
MORNING_BIAS_UNTIL = 11          # když do té doby nevyjde (výpadek), dnešní bias se už neposílá
MORNING_BIAS_DAYS = [0, 1, 2, 3, 4]
MORNING_BIAS_MODEL = "claude-sonnet-5-5"
MORNING_BIAS_NEWS_MAX = 40       # kolik nejdůležitějších titulků přes noc dostane AI
# (název, Yahoo symbol) – změna od včerejší uzavírky US trhu (22:00 našeho času)
MORNING_BIAS_FUTURES = [("US100", "NQ=F"), ("US500", "ES=F"), ("US30", "YM=F")]
MORNING_BIAS_OVERNIGHT = [("DXY", "DX-Y.NYB"), ("EUR/USD", "EURUSD=X"), ("Ropa WTI", "CL=F"),
                          ("Zlato", "GC=F"), ("Bitcoin", "BTC-USD")]
MORNING_BIAS_ASIA = [("Nikkei", "^N225"), ("Kospi", "^KS11"), ("Tchaj-wan", "^TWII"), ("Hang Seng", "^HSI")]
MORNING_BIAS_DAILY = [("US 10Y výnos", "^TNX", "yield"), ("VIX", "^VIX", "price")]  # včerejší závěr
MORNING_BIAS_TREND = [("US100", "^NDX"), ("US500", "^GSPC"), ("US30", "^DJI")]
MORNING_BIAS_STOCKS = [("Nvidia", "NVDA"), ("AMD", "AMD"), ("Broadcom", "AVGO"), ("Micron", "MU"),
                       ("TSMC", "TSM"), ("Apple", "AAPL"), ("Microsoft", "MSFT"), ("Alphabet", "GOOGL"),
                       ("Amazon", "AMZN"), ("Meta", "META"), ("Tesla", "TSLA")]
MORNING_BIAS_AH_MIN = 1.5        # after-hours pohyb akcie (%), od kterého se ve zprávě zmíní
# Aktualizace biasu před otevřením US trhu (15:30): ranní verdikt + co se od rána změnilo
# (data ve 14:30, premarket velkých firem, futures od rána, Evropa, nové zprávy). Vypnout = False.
BIAS_UPDATE = True
BIAS_UPDATE_TIME = (15, 15)      # (hodina, minuta) místního času
BIAS_UPDATE_UNTIL = (15, 50)     # když do té doby nevyjde, dnes se už neposílá
BIAS_UPDATE_EUROPE = [("DAX", "^GDAXI"), ("Euro Stoxx 50", "^STOXX50E")]
# 🥇 Bias pro XAUUSD – stejně jako indexy: ráno (MORNING_BIAS_HOUR) a před otevřením NY (BIAS_UPDATE_TIME).
# Zprávy o zlatě se během dne neposílají – bot je čte jen pro tuto analýzu. Vypnout = False.
GOLD_BIAS = True
GOLD_BIAS_SYMBOL = "GC=F"        # zlaté futures (COMEX) – pohyb odpovídá XAUUSD
GOLD_BIAS_RELATED = [("Stříbro", "SI=F"), ("DXY", "DX-Y.NYB"), ("EUR/USD", "EURUSD=X"),
                     ("USD/JPY", "JPY=X"), ("US500 fut.", "ES=F"), ("Ropa WTI", "CL=F")]
GOLD_BIAS_NEWS_MAX = 20          # kolik zpráv o zlatě dostane AI (+ 15 hlavních makro zpráv)
GOLD_NEWS_PATTERN = (r"\bgold\b|\bbullion\b|\bXAU|\bprecious metals?\b|\bsilver\b|\bsafe[- ]haven\b|"
                     r"\bcentral banks?\b.*\b(buy\w*|purchas\w*|reserves?)\b|\bPBO?C\b.*\bgold|\bSPDR Gold\b|\bGLD\b")

# Souhrn zpráv dne po kategoriích – po zavření US trhu (22:00), po–pá.
# Bere titulky top agentur z Google News za celý den, vybere nejdůležitější podle skóre.
DAY_DIGEST_HOUR = 23            # místní čas, hodina zavření US trhu je 22:00 (None = vypnuto); např. 22.5 = 22:30
DAY_DIGEST_DAYS = [0, 1, 2, 3, 4]
DAY_DIGEST_MIN_SCORE = 5        # slabší titulky se do souhrnu nedostanou
DAY_DIGEST_PER_COMPANY = 2      # max. zpráv o jedné firmě (Nvidia, Anthropic…), ať je souhrn pestrý
# Souhrn s AI: zprávy rozdělené na 🟢 bullish / 🔴 bearish s hodnocením 0–10.
# Bez AI (chybí klíč / chyba API) přijde souhrn po kategoriích níže.
DAY_DIGEST_AI = True
DIGEST_AI_MODEL = "claude-haiku-5-5"
DAY_DIGEST_AI_MIN = 5           # slabší zprávy do souhrnu nepatří
DAY_DIGEST_MAX_PER_SIDE = 7     # max. bullish a max. bearish zpráv za den
DAY_DIGEST_CANDIDATES = 45      # kolik nejlepších titulků dne poslat AI k ohodnocení
# Týdenní souhrn novinek (v sobotu spolu s týdenním souhrnem): nejsilnější zprávy z denních souhrnů
WEEK_DIGEST = True
WEEK_DIGEST_MAX_PER_SIDE = 8
# (nadpis, regex, max. počet zpráv) – titulek patří do PRVNÍ kategorie, která sedí (pořadí je důležité)
DAY_DIGEST_CATEGORIES = [
    ("💻 AI / tech", "|".join(p for _n, p in COMPANY_WATCH["companies"]) + r"|\bAI\b|\bchips?\b|\bsemiconductors?\b|" + SECURITY_PATTERN, 5),
    ("🏦 Fed / dolar", r"\bFed\b|\bFed's\b|\bFOMC\b|\bPowell\b|\brate (hike|cut)s?\b|\bTreasur(y|ies)\b|\byields?\b|\bdollar\b|\binflation\b|\bCPI\b|\bPCE\b|\bpayrolls?\b|\bjobs\b|\bGDP\b|\bretail sales\b|\bBessent\b", 3),
    ("📈 Akcie", r"\bWall Street\b|\bstocks?\b|\bS&P\b|\bNasdaq\b|\bDow\b|\bVIX\b|\bvolatility\b|\bequit\w*|\bsell-?off\b", 2),
    ("🌍 Geopolitika", r"\bIran\w*|\bIsrael\w*|\bRussia\w*|\bUkrain\w*|\bChina\b|\bChinese\b|\bXi\b|\bPutin\b|\btariffs?\b|\bsanctions?\b|\bHormuz\b|\bmissiles?\b|\battacks?\b|\bHouthis?\b", 2),
]

# ---------------------------------------------------------------------------
# NEDĚLNÍ SLOVNÍČEK ZKRATEK
# Nahoře zkratky, které vycházejí v nadcházejícím týdnu (USD, vysoký i střední dopad),
# i s časem a tím, jak obvykle hýbou trhem. Pod tím zbytek slovníku jednou větou.
# ---------------------------------------------------------------------------
GLOSSARY_WEEKDAY = 6      # 6 = neděle (None = vypnuto)
GLOSSARY_HOUR = 18        # místní čas
GLOSSARY_IMPACTS = ["High", "Medium"]
_UP_INFL = "Vyšší než čekáno → trh čeká přísnější Fed (vyšší sazby) → dolar a výnosy nahoru, akcie a zlato dolů. Nižší → opak."
_UP_GROWTH = "Silnější než čekáno → zdravá ekonomika → dolar a výnosy spíš nahoru. Slabší → dolar dolů, roste šance na nižší sazby."
# (zkratka, regex na název události ve ForexFactory | None, co to je, jak to hýbe trhem)
# Událost patří k PRVNÍ zkratce, která sedí → konkrétnější (Core …) musí být dřív.
GLOSSARY = [
    ("Core CPI", r"^Core CPI\b",
     "jádrová spotřebitelská inflace – CPI bez potravin a energií, které hodně kolísají. Trh i Fed ji sledují víc než celkové CPI.",
     _UP_INFL),
    ("CPI", r"^CPI\b",
     "Consumer Price Index – index spotřebitelských cen, hlavní měřítko inflace v USA (úřad BLS, kolem poloviny měsíce, 14:30).",
     _UP_INFL),
    ("Core PCE", r"^Core PCE\b",
     "Personal Consumption Expenditures bez potravin a energií – inflace, kterou Fed oficiálně měří proti cíli 2 % (úřad BEA, konec měsíce, 14:30).",
     _UP_INFL + " Trh ho zčásti zná dopředu z CPI a PPI, proto bývá reakce menší."),
    ("PCE", r"^PCE\b|\bPersonal (Spending|Income)\b",
     "Personal Consumption Expenditures – výdaje domácností a jejich cenový index (BEA, konec měsíce). Personal Spending/Income = útrata a příjmy domácností.",
     _UP_INFL),
    ("Core PPI", r"^Core PPI\b",
     "jádrové ceny výrobců – PPI bez potravin a energií.",
     _UP_INFL),
    ("PPI", r"^PPI\b",
     "Producer Price Index – ceny, za které prodávají výrobci a firmy. Předzvěst spotřebitelské inflace (BLS, měsíčně, 14:30).",
     _UP_INFL),
    ("GDP Price Index", r"\bGDP Price Index\b",
     "deflátor HDP – inflace v celé ekonomice, vychází spolu s HDP.",
     _UP_INFL),
    ("GDP", r"\bGDP\b",
     "Gross Domestic Product – HDP, růst ekonomiky za čtvrtletí přepočtený na roční tempo (BEA). Tři verze: Advance (první odhad) → Prelim/Second → Final/Third.",
     _UP_GROWTH + " Největší váhu má první odhad, revize hýbou trhem méně."),
    ("NFP", r"^Non-Farm Employment Change\b",
     "Non-Farm Payrolls – kolik pracovních míst přibylo mimo zemědělství (BLS, obvykle první pátek v měsíci, 14:30). Nejsledovanější číslo měsíce.",
     "Víc míst než čekáno → silná ekonomika → dolar a výnosy nahoru, menší šance na nižší sazby. Míň → opak."),
    ("ADP", r"^ADP\b",
     "odhad zaměstnanosti v soukromém sektoru od mzdové firmy ADP, vychází dva dny před NFP. Naznačuje NFP, ale často se od něj liší.",
     _UP_GROWTH),
    ("Unemployment Rate", r"^Unemployment Rate\b",
     "míra nezaměstnanosti – ze stejné zprávy jako NFP.",
     "Vyšší než čekáno → slabší trh práce → dolar dolů, roste šance na nižší sazby."),
    ("Average Hourly Earnings", r"^Average Hourly Earnings\b",
     "průměrná hodinová mzda – ze zprávy NFP. Rychlý růst mezd = riziko inflace.",
     _UP_INFL),
    ("Jobless Claims", r"^Unemployment Claims\b",
     "Initial Jobless Claims – nové žádosti o podporu v nezaměstnanosti (ministerstvo práce, každý čtvrtek 14:30). Nejčerstvější údaj o trhu práce.",
     "Víc žádostí než čekáno → slabší trh práce → dolar dolů. Méně → dolar nahoru."),
    ("JOLTS", r"\bJOLTS\b",
     "Job Openings and Labor Turnover Survey – počet volných pracovních míst (BLS, 16:00, se zpožděním asi měsíc).",
     "Víc volných míst → napjatý trh práce → tlak na mzdy a inflaci → dolar nahoru."),
    ("ISM PMI", r"^ISM\b",
     "průzkum mezi nákupními manažery firem (Institute for Supply Management): průmysl 1. pracovní den v měsíci, služby 3. pracovní den, 16:00. Nad 50 = růst, pod 50 = pokles.",
     _UP_GROWTH + " Hodně se sleduje i složka Prices (ceny) jako signál inflace."),
    ("Flash PMI", r"^Flash .*PMI\b",
     "S&P Global PMI – předběžný (flash) průzkum nálady ve firmách ze druhé poloviny měsíce, 15:45. Nad 50 = růst, pod 50 = pokles.",
     _UP_GROWTH),
    ("Retail Sales", r"Retail Sales\b",
     "maloobchodní tržby (Census Bureau, polovina měsíce, 14:30). Spotřeba tvoří asi dvě třetiny americké ekonomiky. Core = bez aut.",
     _UP_GROWTH),
    ("UoM", r"\bUoM\b",
     "University of Michigan – nálada spotřebitelů (Consumer Sentiment) a jejich inflační očekávání (Inflation Expectations). Předběžně v polovině měsíce, finálně na konci, 16:00.",
     "Vyšší inflační očekávání → přísnější Fed → dolar nahoru. Samotná nálada hýbe trhem méně."),
    ("CB Consumer Confidence", r"^CB Consumer Confidence\b",
     "důvěra spotřebitelů podle Conference Board (poslední úterý v měsíci, 16:00).",
     _UP_GROWTH + " Reakce trhu bývá spíš menší."),
    ("Durable Goods", r"Durable Goods\b",
     "objednávky zboží dlouhodobé spotřeby (letadla, stroje, auta). Core = bez dopravy, protože objednávky letadel hodně kolísají. Ukazuje investice firem.",
     _UP_GROWTH),
    ("FOMC Minutes", r"^FOMC Meeting Minutes\b",
     "zápis ze zasedání Fedu, vychází 3 týdny po něm (20:00). Ukazuje, jak moc se členové přikláněli k vyšším nebo nižším sazbám.",
     "Jestřábí tón (víc členů pro vyšší sazby) → dolar nahoru, akcie dolů. Holubičí → opak."),
    ("FOMC", r"^FOMC\b|^Federal Funds Rate\b",
     "Federal Open Market Committee – výbor Fedu, který 8× ročně rozhoduje o úrokové sazbě (Federal Funds Rate). Rozhodnutí ve 20:00, tisková konference ve 20:30.",
     "Vyšší sazby nebo jestřábí výhled → dolar a výnosy nahoru, akcie a zlato dolů. Trh reaguje hlavně na překvapení a na tón tiskovky."),
    ("Fed Chair / FOMC Member", r"\bPowell\b|\bFed Chair\b|^FOMC Member\b",
     "projev předsedy Fedu nebo člena FOMC.",
     "Náznaky vyšších sazeb (jestřábí) → dolar nahoru. Náznaky nižších (holubičí) → dolar dolů."),
    ("Crude Oil Inventories", r"^Crude Oil Inventories\b",
     "týdenní změna zásob ropy v USA (EIA, středa 16:30).",
     "Pokles zásob víc než čekáno → vyšší poptávka → ropa nahoru. Růst zásob → ropa dolů."),
    ("Empire State / Philly Fed", r"\bEmpire State\b|\bPhilly Fed\b",
     "regionální průzkumy průmyslu od Fedu v New Yorku a Filadelfii (polovina měsíce, 14:30). Nad 0 = růst.",
     _UP_GROWTH),
    ("Bydlení", r"Building Permits|Housing Starts|Home Sales",
     "data o bydlení: stavební povolení, zahájené stavby, prodeje nových a starších domů. Citlivá na úrokové sazby.",
     "Trhem hýbou spíš méně, ukazují ale, jak ekonomika snáší vysoké sazby."),
    ("Trade Balance", r"Trade Balance\b",
     "obchodní bilance – vývoz minus dovoz.",
     "Hýbe trhem málo, sleduje se hlavně kvůli clům."),
    ("Aukce dluhopisů", r"Bond Auction|Note Auction",
     "aukce státních dluhopisů (Treasuries).",
     "Slabá poptávka → výnosy nahoru → obvykle silnější dolar, slabší akcie."),
]
# Obecné pojmy z kalendáře – na konec zprávy
GLOSSARY_TERMS = [
    ("m/m · q/q · y/y", "změna proti minulému měsíci / čtvrtletí / stejnému období loni"),
    ("Core", "jádrový ukazatel bez potravin a energií (u maloobchodu bez aut, u objednávek bez dopravy)"),
    ("Flash · Advance · Prelim · Final", "předběžná → konečná verze téhož čísla"),
    ("Forecast · Previous · Actual", "očekávání analytiků / minulá hodnota / skutečný výsledek. Trh se hýbe podle rozdílu Actual proti Forecast, ne podle samotné hodnoty"),
    ("bp · bps", "bazický bod = 0,01 procentního bodu (25 bps = 0,25 %)"),
    ("hawkish · dovish", "jestřábí (pro vyšší sazby, silnější dolar) / holubičí (pro nižší sazby)"),
]
