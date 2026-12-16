"""Checker (runs every ~10 min): pulls every board in boards.json plus the SimplifyJobs aggregator
feed, keeps US-based, undergrad-eligible intern/co-op postings in two lanes, diffs against
data/postings.json, and posts new ones to Discord.

Lanes:
  * chip: hardware / chip-design titles (RTL, DV, FPGA, silicon validation, ...).
  * materials: titles that look like process/materials work, kept only when the description explicitly
    names materials science (or MSE / materials engineering) AND the role is chip-related (the
    description mentions semiconductors/wafers/fabs/packaging/..., or the board is a chip company).

Every kept posting also gets a lean (ECE / MatSE / Both, from its title + description) and outreach
links: emails printed in the description plus LinkedIn people searches for the company's recruiters
and the team. Alumni searches use the SCHOOL env var (Discord only; never written to the public data).

Filters:
  * US only: a posting needs at least one US location (multi-country postings are kept if one site
    is in the US). Workday searches use the board's own "United States" facet.
  * Undergrad only: titles naming PhD/Master's/MBA/graduate/new-grad are dropped, and the job
    description (or Simplify's degree field) is checked once per posting for grad-only language.

Env: DISCORD_WEBHOOK_URL (optional), DISCORD_USER_ID (optional, @mentions you), SCHOOL (optional), SEND_TEST, SITE_URL, GITHUB_OUTPUT (set by Actions).
"""
import functools, html, json, os, re, subprocess, sys, time, urllib.error, urllib.parse, urllib.request
import concurrent.futures as cf
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BOARDS = json.loads((ROOT / "tracker/boards.json").read_text())
STATE = ROOT / "data/postings.json"
UA = {"User-Agent": "internship-tracker/1.0 (+github actions)"}
SIMPLIFY = "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json"
SOURCES = BOARDS + [{"company": "SimplifyJobs feed", "ats": "simplify"}]

# --- title filters -----------------------------------------------------------------------------
INTERN = re.compile(r"\b(intern|interns|internship|internships|co-?op|co-?ops)\b", re.I)
ROLE = re.compile(r"(rtl|asic|fpga|verification|\bdv\b|silicon|validation|hardware|digital|chip|\bsoc\b|"
                  r"emulation|logic design|ic design|circuit|test engineer|electrical|firmware|post-?si|bring-?up|dft)", re.I)
EXCLUDE = re.compile(r"(sales|finance|marketing|legal|hr intern|recruit|accounting|tax|procurement|supply chain|"
                     r"facilities|mechanical|quant|\bsenior\b|\bstaff\b|principal|manager)", re.I)
# materials lane: broad title net, then the description has to qualify (see mat_reason)
MAT_TITLE = re.compile(r"(material|process|thin[- ]?film|deposition|\betch|\bcmp\b|lithograph|metrology|packag|yield|"
                       r"\bdevice|semiconductor|\bfab\b|fabrication|wafer|reliability|failure analysis|characteriz|"
                       r"integration|crystal|epitax|\bcvd\b|\bald\b|\bpvd\b|surface|chemi|metallurg|polymer|ceramic|"
                       r"technology development|\bmodule\b|photonic|nano|microelectronic|\bmems\b|cleanroom)", re.I)
# at chip companies, any engineering/science intern title is worth one description check
MAT_TITLE_SEMI = re.compile(r"(engineer|engineering|scien|research|r&d|technician|technolog)", re.I)
MAT_EXCLUDE = re.compile(r"(sales|finance|marketing|legal|hr intern|recruit|accounting|tax|procurement|facilities|"
                         r"\bquant\b|\bsenior\b|\bstaff\b|principal|manager|software|front-?end|back-?end|full[- ]?stack|"
                         r"\bweb\b|data scien|machine learning|\bml\b|\bai\b|\bit\b|cyber|product|business|"
                         r"\bhr\b|communications|audit)", re.I)
MATSCI = re.compile(r"(materials?\s+science|materials?\s+(and|&)\s+(science|engineering)|materials\s+engineering|"
                    r"\bmatse\b|\bmse\b|metallurg)", re.I)
# strong signals only: "clean room", "packaging" or "Silicon Valley" alone also show up in pharma/consumer postings
CHIP_CTX = re.compile(r"(semiconductor|\bwafers?\b|\bsilicon\b(?!\s+valley)|integrated circuit|\bchips?\b|"
                      r"\bfabs?\b|(advanced|chip|ic|semiconductor|wafer)[- ]level packaging|advanced packaging|"
                      r"lithograph|\bcmos\b|transistor|foundry|microelectronic|\bmems\b|photonic integrated|epitax)", re.I)
GRAD_TITLE = re.compile(r"(ph\.?\s?d|doctoral|post-?doc|master'?s|\bm\.?s\.?\b(?! office)|\bmba\b|\bgraduate\b|"
                        r"\bgrad\b|new college grad|\bncg\b|full[- ]time)", re.I)

# --- location ----------------------------------------------------------------------------------
STATE_NAMES = ("Alabama,Alaska,Arizona,Arkansas,California,Colorado,Connecticut,Delaware,Florida,Georgia,Hawaii,"
               "Idaho,Illinois,Indiana,Iowa,Kansas,Kentucky,Louisiana,Maine,Maryland,Massachusetts,Michigan,"
               "Minnesota,Mississippi,Missouri,Montana,Nebraska,Nevada,New Hampshire,New Jersey,New Mexico,New York,"
               "North Carolina,North Dakota,Ohio,Oklahoma,Oregon,Pennsylvania,Rhode Island,South Carolina,"
               "South Dakota,Tennessee,Texas,Utah,Vermont,Virginia,Washington,West Virginia,Wisconsin,Wyoming").split(",")
ABBR = ("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK "
        "OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC").split()
US_POS = re.compile(
    r"(united states|\bu\.?s\.?a\.?\b|\bu\.s\.|^us\b|\bus[-, ]|\bus$|remote.{0,10}\bus\b|"
    r"\b(" + "|".join(map(re.escape, STATE_NAMES)) + r")\b|"
    r"(,|-|\s)\s?(" + "|".join(ABBR) + r")\b(?!-)|"
    r"\b(sf|nyc|la|san francisco|new york|san jose|san diego|los angeles|boston|seattle|austin|chicago|"
    r"santa clara|sunnyvale|mountain view|palo alto|cupertino|milpitas|redmond|hillsboro|folsom|"
    r"bay area|silicon valley|pittsburgh|atlanta|denver|boulder|houston|dallas|phoenix|chandler|"
    r"tempe|portland|raleigh|durham|cambridge, ma|somerville|burlingame|irvine|san mateo)\b)", re.I)
NON_US = re.compile(r"(china|shanghai|beijing|shenzhen|taiwan|taipei|hsinchu|israel|tel aviv|petah|yokneam|haifa|"
                    r"india|bangalore|bengaluru|hyderabad|pune|noida|malaysia|penang|kulim|poland|gdansk|krakow|"
                    r"philippines|thailand|mexico|guadalajara|japan|tokyo|kanagawa|singapore|vietnam|ireland|cork|"
                    r"limerick|dublin|spain|valencia|italy|milan|florence|germany|munich|berlin|dresden|"
                    r"united kingdom|\buk\b|england|scotland|london|bristol|cambridge, uk|edinburgh|"
                    r"korea|seoul|canada|ontario|quebec|british columbia|toronto|ottawa|montreal|markham|"
                    r"waterloo|vancouver|kanata|australia|brisbane|sydney|new zealand|auckland|switzerland|"
                    r"zurich|adliswil|netherlands|amsterdam|eindhoven|denmark|aarhus|france|paris|rennes|"
                    r"sophia|grenoble|argentina|cordoba|hungary|budapest|norway|oslo|brazil|belo horizonte|"
                    r"hong kong|gurgaon|gift city|romania|czech|austria|belgium|sweden|finland|egypt|"
                    r", (on|qc|bc|ab)\b)", re.I)


def us_status(loc):
    """True = has a US site, False = only non-US sites, None = can't tell."""
    parts = [p.strip() for p in re.split(r"[;|\n]| or |/(?=\s*[A-Z])", loc or "") if p.strip()]
    if any(US_POS.search(p) and not NON_US.search(p) for p in parts):
        return True
    if any(NON_US.search(p) for p in parts):
        return False
    return None


# --- degree level --------------------------------------------------------------------------------
GRAD = re.compile(r"(ph\.?\s?d|doctoral|doctorate|master'?s|\bm\.\s?s\.?\b|\bms\b(?=\s*(in|degree|or|/|,|student|program|candidate))|\bmsee\b|graduate (student|degree|"
                  r"program|level|school)|\bmba\b)", re.I)
UG = re.compile(r"(bachelor|undergrad|\bb\.\s?s\.?\b|\bbs\b|\bbsee\b|\bb\.?\s?eng|\bbsc\b|\bb\.?a\.?sc|"
                r"sophomore|junior|freshman|rising senior|senior year|associate'?s)", re.I)
GRAD_PURSUIT = re.compile(r"(pursuing|enrolled in|working towards?|candidate for)[^.;\n]{0,40}"
                          r"(ph\.?\s?d|doctora|master|\bm\.\s?s\b|\bms\b|graduate degree)", re.I)
UG_PURSUIT = re.compile(r"(pursuing|enrolled in|working towards?|candidate for)[^.;\n]{0,60}"
                        r"(bachelor|undergrad|\bb\.\s?s\b|\bbs\b|bsee|b\.?\s?eng)", re.I)


def grad_only(text):
    t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(html.unescape(text or ""))))
    if not t.strip():
        return False
    if GRAD_PURSUIT.search(t) and not UG_PURSUIT.search(t):
        return True
    return bool(GRAD.search(t)) and not UG.search(t)


# --- fetching ------------------------------------------------------------------------------------
def http_json(url, data=None, timeout=60):
    req = urllib.request.Request(url, data=data, headers={**UA, **({"Content-Type": "application/json"} if data else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def curl_json(url, body=None):
    """Workday rate-limits Python's TLS client, so shell out to curl."""
    cmd = ["curl", "-s", "--max-time", "60", "-w", "\n%{http_code}", "-H", "Accept: application/json", "-A", "Mozilla/5.0"]
    if body is not None:
        cmd += ["-X", "POST", "-H", "Content-Type: application/json", "-d", json.dumps(body)]
    r = subprocess.run(cmd + [url], capture_output=True, text=True)
    out, _, code = r.stdout.rpartition("\n")
    if r.returncode or not code.startswith("2"):
        snippet = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", out))[:80]
        raise RuntimeError(f"HTTP {code or '-'} (curl {r.returncode}) {snippet} for {url}")
    return json.loads(out)


def job(title, url, loc, desc=None, **kw):
    return {"title": title, "url": url, "location": loc or "", "desc": desc, **kw}


def workday_facets(facets):
    """Find this tenant's 'United States' location facet value, if it has one."""
    us = {}

    def walk(fs, param=None):
        for f in fs:
            if "values" in f:
                walk(f["values"], f.get("facetParameter") or param)
            elif param:
                d = f.get("descriptor", "")
                if re.fullmatch(r"(united states( of america)?|usa|us)", d.strip(), re.I) and param != "locations":
                    us.setdefault(param, []).append(f["id"])
    walk(facets)
    return us


def fetch_workday(b):
    base = f"https://{b['host']}/wday/cxs/{b['tenant']}/{b['site']}"
    first = curl_json(f"{base}/jobs", {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "intern"})
    # Job-type facets are unreliable (Intel files interns as "Full time"), so search text + US facet only.
    us = workday_facets(first.get("facets", []))
    out = {}
    for q in ["intern", "co-op"]:
        dry = 0
        for off in range(0, 1000, 20):
            d = curl_json(f"{base}/jobs", {"appliedFacets": us, "limit": 20, "offset": off, "searchText": q})
            posts = [j for j in d.get("jobPostings", []) if "title" in j]
            for j in posts:
                url = f"https://{b['host']}/{b['site']}{j['externalPath']}"
                # with the US facet applied every result has a US site; otherwise resolve later from the path
                loc = j.get("locationsText", "")
                if us and us_status(loc) is not True:
                    loc = f"{loc} (US)" if loc else "United States"
                out[url] = job(j["title"], url, loc, detail=f"{base}{j['externalPath']}")
            time.sleep(0.7)
            # results are relevance-ranked and some tenants return every job, so stop after 3 pages with no interns
            dry = 0 if any(INTERN.search(j["title"]) for j in posts) else dry + 1
            if len(posts) < 20 or off + 20 >= d.get("total", 0) or dry >= 3:
                break
    return list(out.values())


def oracle_api(host, path, params):
    return http_json(f"https://{host}/hcmRestApi/resources/latest/{path}?" + params, timeout=60)


def fetch_oracle(b):
    """Oracle Cloud recruiting (TI, onsemi, Coherent): public REST API behind their CandidateExperience sites."""
    out = {}
    for q in ["intern", "co-op"]:
        for off in range(0, 1000, 25):
            d = oracle_api(b["host"], "recruitingCEJobRequisitions",
                           "onlyData=true&expand=requisitionList.secondaryLocations&finder=findReqs;"
                           f"siteNumber={b['site']},keyword={urllib.parse.quote(q)},limit=25,offset={off}")["items"][0]
            reqs = d.get("requisitionList") or []
            for r in reqs:
                url = f"https://{b['host']}/hcmUI/CandidateExperience/en/sites/{b['site']}/job/{r['Id']}"
                locs = [r.get("PrimaryLocation") or ""] + [s.get("Name", "") for s in r.get("secondaryLocations") or []]
                if r.get("PrimaryLocationCountry") == "US":
                    locs.append("United States")
                out[url] = job(r["Title"], url, "; ".join(dict.fromkeys(filter(None, locs))), detail=url)
            if len(reqs) < 25 or off + 25 >= d.get("TotalJobsCount", 0):
                break
    return list(out.values())


def oracle_desc(host, site, jid):
    d = oracle_api(host, "recruitingCEJobRequisitionDetails",
                   f"expand=all&onlyData=true&finder=ById;Id=%22{jid}%22,siteNumber={site}")["items"]
    if not d:
        return ""
    return " ".join(d[0].get(k) or "" for k in ("ExternalDescriptionStr", "ExternalQualificationsStr",
                                                 "ExternalResponsibilitiesStr"))


@functools.lru_cache(maxsize=None)
def ashby_board(slug):
    return {j["id"]: j for j in http_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")["jobs"]}


def url_desc(url):
    """Description for a posting known only by its URL (Simplify feed): use the ATS's API when we recognise it,
    else the page's text (JS-only pages give little, which just means no materials-science match)."""
    u = urllib.parse.urlparse(url)
    host, path = u.netloc.lower(), u.path
    if "greenhouse.io" in host and (m := re.search(r"^/(?:embed/job_app\?)?([^/]+)/jobs/(\d+)", path)):
        return http_json(f"https://boards-api.greenhouse.io/v1/boards/{m[1]}/jobs/{m[2]}").get("content", "")
    if host == "jobs.lever.co" and (m := re.match(r"^/([^/]+)/([0-9a-f-]{36})", path)):
        j = http_json(f"https://api.lever.co/v0/postings/{m[1]}/{m[2]}")
        return j.get("descriptionPlain", "") + " ".join(l.get("content", "") for l in j.get("lists", []))
    if host == "jobs.ashbyhq.com" and (m := re.match(r"^/([^/]+)/([0-9a-f-]{36})", path)):
        return (ashby_board(m[1]).get(m[2]) or {}).get("descriptionPlain", "")
    if host.endswith("myworkdayjobs.com") and (m := re.match(r"^/(?:[a-z]{2}-[A-Z]{2}/)?([^/]+)(/job/.+)$", path)):
        info = curl_json(f"https://{u.netloc}/wday/cxs/{host.split('.')[0]}/{m[1]}{m[2]}").get("jobPostingInfo", {})
        return info.get("jobDescription", "")
    if "oraclecloud.com" in host and (m := re.search(r"/sites/([^/]+)/job/(\d+)", path)):
        return oracle_desc(u.netloc, m[1], m[2])
    r = subprocess.run(["curl", "-sL", "--fail", "--max-time", "30", "--max-filesize", "3000000", "-A", "Mozilla/5.0", url],
                       capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise RuntimeError(f"curl exit {r.returncode}")
    return re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", r.stdout, flags=re.S | re.I)


def simplify_ok(x):
    if not (x.get("active") and x.get("is_visible", True)):
        return False
    terms = x.get("terms") or []
    yrs = [int(y) for t in terms for y in re.findall(r"20\d\d", t)]
    if yrs and max(yrs) < 2027:  # past terms
        return False
    degrees = x.get("degrees") or []
    if degrees and not any(re.search(r"bachelor|associate", d, re.I) for d in degrees):
        return False
    return True


def fetch(b):
    a = b["ats"]
    if a == "greenhouse":
        d = http_json(f"https://boards-api.greenhouse.io/v1/boards/{b['slug']}/jobs", timeout=120)
        return [job(j["title"], j["absolute_url"], (j.get("location") or {}).get("name", ""),
                    detail=f"https://boards-api.greenhouse.io/v1/boards/{b['slug']}/jobs/{j['id']}") for j in d["jobs"]]
    if a == "lever":
        d = http_json(f"https://api.lever.co/v0/postings/{b['slug']}?mode=json")
        return [job(j["text"], j["hostedUrl"], "; ".join(filter(None, [j.get("categories", {}).get("location", ""),
                    *j.get("categories", {}).get("allLocations", []), j.get("country", "")])),
                    desc=j.get("descriptionPlain", "") + " ".join(l.get("content", "") for l in j.get("lists", [])))
                for j in d]
    if a == "ashby":
        d = http_json(f"https://api.ashbyhq.com/posting-api/job-board/{b['slug']}")
        return [job(j["title"], j["jobUrl"], "; ".join(filter(None, [j.get("location", ""),
                    *[s.get("location", "") for s in j.get("secondaryLocations", [])],
                    ((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry", "")])),
                    desc=j.get("descriptionPlain", "")) for j in d["jobs"]]
    if a == "workday":
        return fetch_workday(b)
    if a == "simplify":
        d = http_json(SIMPLIFY, timeout=120)
        # every category: materials roles land under "AI/ML/Data" and "Software" too; desc is resolved from the url
        return [job(x["title"], x["url"], "; ".join(x.get("locations", [])),
                    company=x["company_name"].strip(), terms=x.get("terms", []), simplify_cat=x.get("category"))
                for x in d if simplify_ok(x)]
    if a == "oracle":
        return fetch_oracle(b)
    raise ValueError(a)


def fetch_desc(j):
    """Full description for a candidate posting (only called once per new posting)."""
    if j.get("desc") is not None:
        return j["desc"], None
    if not j.get("detail"):
        return url_desc(j["url"]), None
    if "oraclecloud.com" in j["detail"]:
        u = urllib.parse.urlparse(j["detail"])
        m = re.search(r"/sites/([^/]+)/job/(\d+)", u.path)
        return oracle_desc(u.netloc, m[1], m[2]), None
    if "myworkdayjobs" in j["detail"]:
        info = curl_json(j["detail"]).get("jobPostingInfo", {})
        locs = "; ".join([info.get("location", ""), *info.get("additionalLocations", []),
                          (info.get("country") or {}).get("descriptor", "")])
        return info.get("jobDescription", ""), locs
    return http_json(j["detail"]).get("content", ""), None


def title_ok(title):
    return bool(INTERN.search(title) and ROLE.search(title) and not EXCLUDE.search(title) and not GRAD_TITLE.search(title))


def title_lane(title, semi=False, simplify_cat=None):
    """'chip', 'materials' (needs the description check) or None."""
    if not INTERN.search(title) or GRAD_TITLE.search(title):
        return None
    if title_ok(title) and simplify_cat in (None, "Hardware"):
        return "chip"
    if not MAT_EXCLUDE.search(title) and (MAT_TITLE.search(title) or (semi and MAT_TITLE_SEMI.search(title))):
        return "materials"
    return None


def plain(text):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(html.unescape(text or "")))).strip()


def mat_reason(desc, semi):
    """None if a materials-lane posting qualifies, else why not."""
    if not MATSCI.search(desc):
        return "no materials science"
    if not (semi or CHIP_CTX.search(desc)):
        return "not chip-related"
    return None


# --- lean + outreach ---------------------------------------------------------------------------
ECE_TERMS = re.compile(r"(\brtl\b|verilog|\bvhdl\b|\bfpga|\basic\b|\buvm\b|cocotb|circuit|schematic|\bpcb\b|"
                       r"electrical engineering|computer engineering|\bece\b|\bee\b|firmware|embedded|"
                       r"digital design|analog|\brf\b|signal integrity|\bspice\b|oscilloscope|\bsoc\b|"
                       r"verification|emulation|logic design|\bdft\b|post-?silicon|bring-?up|microcontroller|"
                       r"\bhdl\b|timing|physical design|layout)", re.I)
MAT_TERMS = re.compile(r"(materials?\s+science|materials\s+engineering|\bmatse\b|\bmse\b|chemistry|chemical engineering|"
                       r"thin[- ]?film|deposition|\bcvd\b|\bpvd\b|\bald\b|\betch|\bcmp\b|lithograph|metrology|"
                       r"\bxrd\b|\btem\b|\bxps\b|\bafm\b|ellipsometr|characteriz|crystal|polymer|corrosion|"
                       r"metallurg|anneal|epitax|process integration|failure analysis|\bfib\b|microscop|"
                       r"spectroscop|ceramic|substrate|\bslurr|photoresist|diffusion|implant)", re.I)


def lean(title, desc):
    """ECE / MatSE / Both, from distinct keyword hits (title hits count 3x)."""
    def score(rx):
        return 3 * len({m[0].lower() for m in rx.finditer(title)}) + len({m[0].lower() for m in rx.finditer(desc)})
    e, m = score(ECE_TERMS), score(MAT_TERMS)
    if m >= 2 and m >= 1.5 * e:
        return "MatSE"
    if e >= 2 and e >= 1.5 * m:
        return "ECE"
    return "Both" if e or m else "ECE"  # title-only chip postings with no signal are chip roles


SKIP_EMAIL = re.compile(r"(accommodat|\bada\b|eeo|disabilit|benefit|privacy|noreply|no-reply|donotreply|"
                        r"talentacquisitionsupport|recruitingsupport|accessib|payroll|ethics|fraud)", re.I)
TITLE_NOISE = re.compile(r"\b(summer|fall|winter|spring|20\d\d|intern(ship)?s?|co-?ops?|student|undergrad(uate)?|"
                         r"\d+ months?|program|intake|duration|the|of)\b", re.I)


def li_search(*words):
    return "https://www.linkedin.com/search/results/people/?keywords=" + urllib.parse.quote(" ".join(w for w in words if w))


def outreach(company, title, desc):
    """Emails the posting itself lists, plus LinkedIn people searches. No scraping of LinkedIn."""
    emails = []
    for e in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", desc):
        e = e.strip(".").lower()
        if not SKIP_EMAIL.search(e) and e not in emails:
            emails.append(e)
    parts = [re.sub(r"\s+", " ", TITLE_NOISE.sub(" ", x)).strip(" &") for x in re.split(r"[-–(),:|/]", title)]
    team = max(parts, key=len) or title
    co = re.sub(r"\s*\(.*\)$", "", company)
    return {"emails": emails[:3],
            "linkedin": [{"label": "University recruiters", "url": li_search(co, "university recruiter")},
                         {"label": f"{team} team", "url": li_search(co, team)}]}


def season(title, terms=()):
    t = (title + " " + " ".join(terms)).lower()
    for s in ("winter", "spring", "fall"):
        if s in t and "summer" not in t:
            return s.capitalize()
    return "Summer"


CATS = [("Design verification", r"verif|\bdv\b"), ("FPGA", r"fpga"),
        ("Validation / test", r"validat|test|bring-?up|post-?si|reliab|evaluation"),
        ("Digital / ASIC design", r"rtl|asic|digital|ic design|silicon|chip|soc|dft|circuit|logic"),
        ("Embedded / firmware", r"firmware|embedded"), ("Electrical / hardware", r".")]


def category(title):
    return next(c for c, p in CATS if re.search(p, title, re.I))


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def discord_post(hook, payload, tries=5):
    """POST one webhook message, honouring 429 retry_after and retrying 5xx/network errors. True if delivered."""
    body = json.dumps(payload).encode()
    for k in range(tries):
        try:
            req = urllib.request.Request(hook, data=body, headers={**UA, "Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=30).read()
            return True
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try:
                    wait = float(json.loads(e.read() or b"{}").get("retry_after", 2))
                except ValueError:
                    wait = 2
                time.sleep(min(wait, 60) + 0.5)
            elif e.code >= 500:
                time.sleep(2 ** k)
            else:
                print(f"  Discord rejected message: HTTP {e.code} {e.read()[:200]!r}")
                return False
        except Exception as e:
            print(f"  Discord send failed ({type(e).__name__}), retrying")
            time.sleep(2 ** k)
    return False


def discord(embeds, heads=None):
    """Send embeds in batches of 10 (Discord's limit). Plain-text content goes with each batch so the phone
    notification shows what it is (embed-only messages can arrive blank), with an @mention of DISCORD_USER_ID
    if set, which pushes even when the channel is muted for ordinary messages.
    Returns how many embeds (from the front) were delivered."""
    hook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not hook:
        return len(embeds)
    uid = os.environ.get("DISCORD_USER_ID", "").strip()
    heads = heads or [e.get("title", "") for e in embeds]
    sent = 0
    for i in range(0, len(embeds), 10):
        lines = heads[i:i + 10]
        content = (f"<@{uid}> " if uid else "") + ("\n".join(lines) if len(lines) > 1 else lines[0])
        payload = {"username": "Internship Tracker", "content": content[:1900], "embeds": embeds[i:i + 10],
                   "allowed_mentions": {"users": [uid] if uid else []}}
        if not discord_post(hook, payload):
            break
        sent = i + len(embeds[i:i + 10])
        time.sleep(1)
    return sent


def main():
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state = json.loads(STATE.read_text()) if STATE.exists() else {"postings": {}, "boards": {}}
    state.setdefault("rejected", {})  # url -> reason, so descriptions are only fetched once
    first_run = not state["postings"]
    known_boards = {k for k, v in state["boards"].items() if v.get("ok")}
    seen, rejected = state["postings"], state["rejected"]
    prev_open = {u for u, p in seen.items() if p.get("status") == "open"}
    prev_errors = state.get("errors", [])
    live, errors = {}, []

    def run(b):
        try:
            return b, fetch(b), None
        except Exception as e:
            return b, None, f"{type(e).__name__}: {e}"[:160]

    wd = [b for b in SOURCES if b["ats"] == "workday"]
    other = [b for b in SOURCES if b["ats"] != "workday"]
    with cf.ThreadPoolExecutor(12) as ex, cf.ThreadPoolExecutor(4) as wd_ex:  # Workday 429s if pushed harder
        wd_results = wd_ex.map(run, wd)
        results = list(ex.map(run, other)) + list(wd_results)

    # Candidates that pass the title filter; descriptions are checked only for postings not yet decided.
    cands, ok_sources = [], set()
    for b, jobs, err in results:
        state["boards"][b["company"]] = {"ok": err is None, "error": err, "checked": now}
        if err:
            errors.append(f"{b['company']}: {err}")
            continue
        ok_sources.add(b["company"])
        for j in jobs:
            lane = title_lane(j["title"], b.get("semi", False), j.get("simplify_cat"))
            if lane:
                j.setdefault("company", b["company"])
                j.update(source=b["company"], lane=lane, semi=b.get("semi", False))
                cands.append(j)

    def enrich(j, desc):
        d = plain(desc)
        j.update(lean=lean(j["title"], d), outreach=outreach(j["company"], j["title"], d),
                 matsci=bool(MATSCI.search(d)))

    def decide(j):
        url = j["url"]
        prev = seen.get(url, {})
        known = prev.get("status") == "open" and prev.get("verified")
        if known and "lean" in prev:
            return j, None
        if url in rejected and not known:
            return j, rejected[url]
        us = us_status(j["location"])
        if us is False and not known:
            return j, "non-US"
        try:
            desc, locs = fetch_desc(j)
        except Exception as e:
            if known:  # one-time backfill of lean/outreach for an already-accepted posting: fall back to the title
                enrich(j, "")
                return j, None
            return j, f"retry:{type(e).__name__}"
        if known:
            enrich(j, desc)
            return j, None
        if us is None and locs:
            us = us_status(locs)
            j["location"] = locs.strip("; ") if us else j["location"]
        if us is not True:
            return j, "non-US" if us is False else "location unknown"
        if grad_only(desc):
            return j, "grad-only"
        if j["lane"] == "materials" and (why := mat_reason(plain(desc), j["semi"])):
            return j, why
        enrich(j, desc)
        return j, None

    slow = lambda j: "myworkdayjobs" in j["url"] or "oraclecloud" in j["url"]  # rate-limited ATSes
    with cf.ThreadPoolExecutor(8) as ex:
        decided = list(ex.map(decide, [j for j in cands if not slow(j)]))
    with cf.ThreadPoolExecutor(3) as ex:
        decided += list(ex.map(decide, [j for j in cands if slow(j)]))

    board_titles = set()
    for j, why in decided:
        if why:
            if not why.startswith("retry"):
                rejected[j["url"]] = why
            continue
        if j["source"] != "SimplifyJobs feed":
            board_titles.add((norm(j["company"])[:5], norm(j["title"])))
    for j, why in decided:
        if why:
            continue
        if j["source"] == "SimplifyJobs feed" and (norm(j["company"])[:5], norm(j["title"])) in board_titles:
            continue  # same posting already found on the company's own board
        live[j["url"]] = {"company": j["company"], "title": j["title"].strip(), "location": j["location"],
                          "url": j["url"], "source": j["source"], "verified": True, "lane": j["lane"],
                          "category": "Materials / process" if j["lane"] == "materials" else category(j["title"]),
                          "season": season(j["title"], j.get("terms", ())),
                          **{k: j[k] for k in ("lean", "outreach", "matsci") if k in j}}

    mat_seeded = state.get("materials_seeded", False)  # the materials lane's first run is seeded quietly too
    new = []
    for url, p in live.items():
        if url in seen and seen[url].get("status") == "open":
            seen[url].update(p, last_seen=now)
        else:
            p.update(first_seen=seen.get(url, {}).get("first_seen", now), last_seen=now, status="open")
            seen[url] = p
            if p["source"] in known_boards and (mat_seeded or p["lane"] != "materials"):  # new sources seed quietly
                new.append(p)
    if "SimplifyJobs feed" in ok_sources:
        state["materials_seeded"] = True
    closed = []
    for url, p in list(seen.items()):
        if url in live or p.get("status") != "open" or p.get("source", p["company"]) not in ok_sources:
            continue
        if url in rejected or not title_lane(p["title"], True) or not p.get("verified") or us_status(p["location"]) is False:
            # failed or predates the current filters (e.g. dropped by the US facet): remove rather than "close"
            del seen[url]
            continue
        p.update(status="closed", closed_at=now)
        closed.append(p)
    # keep the rejection cache from growing forever: forget urls that no board lists anymore
    listed = {j["url"] for _, jobs, _ in results if jobs for j in jobs}
    state["rejected"] = {u: r for u, r in rejected.items() if u in listed}

    # Outbox: alerts survive a failed Discord send and go out on the next run instead of being lost.
    outbox = [u for u in dict.fromkeys(state.get("outbox", []) + [p["url"] for p in new]) if u in seen]
    site = os.environ.get("SITE_URL", "")
    if first_run or os.environ.get("SEND_TEST") == "true":
        discord([{"title": "Internship tracker is live" if first_run else "Internship tracker test message",
                  "description": f"Tracking **{sum(p['status'] == 'open' for p in seen.values())}** US undergrad chip + "
                                 f"chip-materials intern/co-op postings across {len(ok_sources)} sources. Checking every "
                                 f"~5 minutes; new postings will show up here.\n{site}", "color": 0x2F855A}])
    if outbox and not first_run:
        ps = [seen[u] for u in outbox]
        sent = discord([{"title": f"{p['company']}: {p['title']}"[:256], "url": p["url"], "description": discord_body(p),
                         "color": 0x805AD5 if p.get("lane") == "materials" else 0x3182CE} for p in ps],
                       [f"New posting: {p['company']}, {p['title']} ({p.get('lean', '?')}-leaning)" for p in ps])
        outbox = outbox[sent:]
        if outbox:
            print(f"  {len(outbox)} Discord alert(s) not delivered; will retry next run")
    prev_outbox = state.get("outbox", [])
    state["outbox"] = [] if first_run else outbox

    state.update(last_checked=now, errors=errors)
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state, indent=1, sort_keys=True))
    n_open = sum(p["status"] == "open" for p in seen.values())
    print(f"{now}: {n_open} open, {len(new)} new, {len(closed)} closed, {len(errors)} board errors")
    for e in errors:
        print("  ERR", e)

    changed = bool(new or closed or {u for u, p in seen.items() if p["status"] == "open"} != prev_open
                   or errors != prev_errors or state["outbox"] != prev_outbox)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")


def discord_body(p):
    o = p.get("outreach") or {}
    links = [f"[{l['label']}]({l['url']})" for l in o.get("linkedin", [])]
    school = os.environ.get("SCHOOL", "").strip()  # private: only goes to Discord, never to data/postings.json
    if school:
        co = re.sub(r"\s*\(.*\)$", "", p["company"])
        links.append(f"[{school} alumni]({li_search(co, school)})")
    lines = [f"**{p.get('lean', '?')}**-leaning · {p['category']}"
             + (" · lists materials science" if p.get("matsci") else "") + f" · {p['location'][:120] or 'location n/a'}",
             f"Posting: {p['url']}",
             "LinkedIn: " + " · ".join(links)]
    if o.get("emails"):
        lines.append("Email (from posting): " + ", ".join(o["emails"]))
    return "\n".join(lines)[:4000]


if __name__ == "__main__":
    sys.exit(main())
