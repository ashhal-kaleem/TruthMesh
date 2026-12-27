from abc import ABC, abstractmethod
from typing import Any, Dict, List
import ipaddress
import logging
import json
import re
import socket
import unicodedata
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
from langchain_core.tools import tool
from dotenv import load_dotenv
import os
import whois
import urllib.parse
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
load_dotenv()

# Maximum seconds to wait for a WHOIS lookup before giving up and accepting
# the URL as "probably legitimate" (avoids 30-second stalls per query).
_WHOIS_TIMEOUT_S = 3

# Seconds to wait for the Serper search API before giving up on a query.
_SERPER_TIMEOUT_S = 15

# Load media bias data
_TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(_TOOLS_DIR, "media_bias_data.json"), "r", encoding="utf-8") as file:
    MEDIA_DATA = json.load(file)


def _normalise_domain(value: str) -> str:
    """Normalise a URL or bare domain to a comparable host name.

    The bias dataset stores values like "www.bbc.com/news" while lookups
    arrive as "bbc.com", so both sides must go through this before they
    can ever match.
    """
    host = (value or "").strip().lower()
    host = host.removeprefix("https://").removeprefix("http://")
    host = host.split("/")[0].split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    return host


MEDIA_BIAS_DICT = {}
for _entry in MEDIA_DATA:
    _domain = _normalise_domain(_entry.get("url") or "")
    if _domain and _domain not in MEDIA_BIAS_DICT:
        MEDIA_BIAS_DICT[_domain] = _entry


def media_entry_for_url(url: str):
    """Return the media-bias entry for a URL, or None.

    Tries the exact host first, then parent domains, so
    "news.bbc.com" and "pubmed.ncbi.nlm.nih.gov" still resolve.
    """
    host = _normalise_domain(url)
    while host and "." in host:
        entry = MEDIA_BIAS_DICT.get(host)
        if entry is not None:
            return entry
        host = host.split(".", 1)[1]
    return None


# Dataset publication-date caps exist only to keep benchmark evaluation
# honest (no evidence published after the dataset was built). Production
# fact-checking uses "live": no date cap, current web evidence.
DATASET_DATE_LIMITS = {
    "live": None,
    "feverous": "10/12/2021",
    "hover": "11/16/2020",
    "scifact": "10/3/2020"
}

# The dataset's own credibility wording, mapped onto the single
# High/Medium/Low/Unknown vocabulary the API and frontend understand.
_CREDIBILITY_LABELS = {
    "high credibility": "High",
    "medium credibility": "Medium",
    "mixed credibility": "Medium",
    "low credibility": "Low",
}
_FACTUAL_LABELS = {
    "very high": "High",
    "very_high": "High",
    "high": "High",
    "mostly": "Medium",
    "mostly factual": "Medium",
    "mostly_factual": "Medium",
    "mixed": "Medium",
    "low": "Low",
    "verylow": "Low",
    "very low": "Low",
    "very_low": "Low",
}


def credibility_label(entry) -> str:
    """Map a media-bias entry to High/Medium/Low/Unknown."""
    if not entry:
        return "Unknown"
    credibility = " ".join((entry.get("credibility") or "").lower().split())
    if credibility in _CREDIBILITY_LABELS:
        return _CREDIBILITY_LABELS[credibility]
    factual = (entry.get("factual") or "").strip().lower()
    return _FACTUAL_LABELS.get(factual, "Unknown")


def bias_label(entry) -> str:
    """Human-readable bias label for a media-bias entry."""
    if not entry:
        return "Unknown"
    bias = (entry.get("bias") or "").strip()
    if not bias or bias.lower() == "no media bias rating":
        return "Unknown"
    return bias.replace("-", " ").title().replace(" ", "-")

# Stop-words to skip when building keyword sets
_STOP_WORDS = {
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to",
    "for", "of", "with", "by", "is", "was", "are", "were", "be",
    "been", "being", "have", "has", "had", "do", "does", "did",
    "will", "would", "could", "should", "may", "might", "that",
    "this", "it", "its", "from", "as", "not", "which", "who",
}

_SCRAPE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}
_SCRAPE_TIMEOUT = 8  # seconds per HTTP request
_SCRAPE_MAX_BYTES = 2 * 1024 * 1024  # streamed response cap
_SCRAPE_MAX_REDIRECTS = 3


def _is_public_url(url: str) -> bool:
    """SSRF guard: http/https only, and every resolved address public.

    Evidence URLs come from search results, but a crafted result must not
    make the server fetch loopback/private/link-local targets (cloud
    metadata, LAN services). DNS rebinding between this check and the
    request remains a residual risk, accepted for this deployment.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except (socket.gaierror, UnicodeError):
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return True


def _fetch_public_page(url: str):
    """GET *url* with SSRF checks on every redirect hop and a size cap.

    Returns decoded HTML/text, or None when blocked/oversized/non-HTML.
    """
    current = url
    for _ in range(_SCRAPE_MAX_REDIRECTS + 1):
        if not _is_public_url(current):
            logging.warning("Blocked non-public scrape URL: %s", current)
            return None
        resp = requests.get(
            current, headers=_SCRAPE_HEADERS, timeout=_SCRAPE_TIMEOUT,
            stream=True, allow_redirects=False,
        )
        try:
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location", "")
                if not location:
                    return None
                current = urljoin(current, location)
                continue
            if resp.status_code != 200:
                logging.warning(f"HTTP {resp.status_code} for {current}")
                return None
            content_type = resp.headers.get("Content-Type", "").lower()
            if content_type and not (
                "text/html" in content_type
                or "application/xhtml" in content_type
                or content_type.startswith("text/")
            ):
                logging.warning("Skipping non-HTML %s for %s", content_type, current)
                return None
            chunks, total = [], 0
            for chunk in resp.iter_content(chunk_size=65536):
                total += len(chunk)
                if total > _SCRAPE_MAX_BYTES:
                    logging.warning("Scrape response over cap for %s", current)
                    return None
                chunks.append(chunk)
            return b"".join(chunks).decode(
                resp.encoding or "utf-8", errors="ignore"
            )
        finally:
            resp.close()
    logging.warning("Too many redirects for %s", url)
    return None


class SearchEngineRetriever:
    def __init__(self, dataset: str, headless: bool = True):
        self.skip_query_token = None
        self.server_address = "https://google.serper.dev/search"
        self.dataset = dataset

    def create_content_dict(self, content: list, **kwargs) -> Dict:
        resp_content = {"content": content}
        resp_content.update(**kwargs)
        return resp_content

    def _query_search_server(self, query_term):
        body = {"q": query_term, "num": 10}
        date_limit = DATASET_DATE_LIMITS.get(self.dataset)
        if date_limit:
            body["tbs"] = f"cdr:1,cd_min:,cd_max:{date_limit}"
        payload = json.dumps(body)
        headers = {
            'X-API-KEY': os.getenv("SERPER_API_KEY"),
            'Content-Type': 'application/json'
        }
        try:
            response = requests.post(
                self.server_address,
                headers=headers,
                data=payload,
                timeout=_SERPER_TIMEOUT_S,
            )
        except requests.RequestException as exc:
            logging.error('Search server request failed: %s', exc)
            return []
        if response.status_code == 200:
            try:
                res = response.json()
                return res.get('organic', [])
            except json.JSONDecodeError:
                logging.error('Failed to parse JSON response from search server.')
        logging.error('Search server error. No results retrieved.')
        return []

    def _get_original_url(self, url):
        parsed_url = urlparse(url)
        return f"{parsed_url.netloc}/"

    def _check_valid_url(self, url):
        if not url.startswith(('http://', 'https://')):
            url = 'https://' + url
        parsed_url = urllib.parse.urlparse(url)
        domain = parsed_url.netloc.lower()
        if domain.startswith('www.'):
            domain = domain[4:]

        entry = media_entry_for_url(domain)
        if entry:
            valid_factuality = {
                "very high", "very_high", "high",
                "mostly", "mostly factual", "mostly_factual",
            }
            valid_bias = {
                "least biased", "center", "left-center",
                "right-center", "pro-science",
            }
            if (entry.get("factual", "").lower() in valid_factuality and
                    entry.get("bias", "").lower() in valid_bias):
                return True

        if domain.endswith(".edu") or domain.endswith(".gov") or domain.endswith(".org"):
            return True

        try:
            import socket as _socket

            def _whois_with_timeout(d):
                # Set a per-thread socket timeout so the whois library's own
                # blocking recv() also respects the cap (not just our future).
                _socket.setdefaulttimeout(_WHOIS_TIMEOUT_S)
                try:
                    return whois.whois(d)
                finally:
                    _socket.setdefaulttimeout(None)  # restore default

            with ThreadPoolExecutor(max_workers=1) as _ex:
                _fut = _ex.submit(_whois_with_timeout, domain)
                try:
                    domain_info = _fut.result(timeout=_WHOIS_TIMEOUT_S + 1)
                    if domain_info and domain_info.creation_date:
                        creation_date = (
                            domain_info.creation_date[0]
                            if isinstance(domain_info.creation_date, list)
                            else domain_info.creation_date
                        )
                        if (datetime.now() - creation_date).days / 365 > 5:
                            return True
                except (FuturesTimeoutError, Exception):
                    # WHOIS timed out or errored — accept the domain rather than
                    # discarding an otherwise valid Serper result.
                    logging.debug(
                        "_check_valid_url: WHOIS timeout/error for %r — accepting domain", domain
                    )
                    return True
        except Exception:
            pass

        scientific_domains = [
            'nature.com', 'science.org', 'nih.gov', 'pubmed.ncbi.nlm.nih.gov',
            'sciencedirect.com', 'springer.com', 'wiley.com', 'oxford',
            'cambridge.org', 'cell.com', 'nejm.org', 'thelancet.com',
            'bmj.com', 'pnas.org'
        ]
        if any(sd in domain for sd in scientific_domains):
            return True

        return False

    def _extract_relevant_sentences(self, query: str, sentences: list) -> str:
        """
        Deterministic relevance filter — no Gemini call needed.

        Scores each sentence by how many non-trivial query tokens it contains,
        then returns the top-scoring sentences (up to 6), preserving their
        original order.  Falls back to the first 4 sentences when no sentence
        shares any keyword with the query.
        """
        keywords = {
            w.lower().rstrip("s")          # crude stemming (plurals)
            for w in re.split(r'\W+', query)
            if len(w) > 3 and w.lower() not in _STOP_WORDS
        }
        if not keywords:
            return " ".join(sentences[:4])

        scored = []
        for s in sentences:
            s_lower = s.lower()
            hits = sum(1 for k in keywords if k in s_lower)
            if hits > 0:
                scored.append((hits, s))

        if not scored:
            return " ".join(sentences[:4])

        # Sort descending by score, keep original order for ties
        scored.sort(key=lambda x: -x[0])
        top = [s for _, s in scored[:6]]
        return " ".join(top)

    def _retrieve_single(self, search_query: str):
        if search_query == self.skip_query_token:
            return None

        retrieved_doc = ""
        search_server_resp = self._query_search_server(search_query)
        if not search_server_resp:
            logging.warning(
                f'Server search produced no results for "{search_query}".'
            )
            return retrieved_doc

        for i, rd in enumerate(search_server_resp):
            link_chosen = -1
            original_url = self._get_original_url(rd.get("link", ""))
            if self._check_valid_url(original_url):
                if link_chosen == -1:
                    link_chosen = i
                url = rd.get('link', '')
                title = rd.get('title', '')
                sentences = self.get_details(url)
                snippet = rd.get("snippet", " ")
                if len(sentences) > 1:
                    relevant = self._extract_relevant_sentences(
                        search_query, sentences
                    )
                    if relevant:
                        entry = media_entry_for_url(url)
                        retrieved_doc = json.dumps({
                            "url": url,
                            "title": title,
                            "excerpt": relevant,
                            "credibility_score": credibility_label(entry),
                            "bias_label": bias_label(entry)
                        })
                if retrieved_doc:
                    break

            if not retrieved_doc and link_chosen != -1:
                r = search_server_resp[link_chosen]
                fallback_url = r.get('link', '')
                entry = media_entry_for_url(fallback_url)

                retrieved_doc = json.dumps({
                    "url": fallback_url,
                    "title": r.get('title', ''),
                    "excerpt": r.get('snippet', ' '),
                    "credibility_score": credibility_label(entry),
                    "bias_label": bias_label(entry)
                })

        return retrieved_doc

    def get_details(self, url):
        """Extract content from webpage using requests + BeautifulSoup."""
        try:
            html = _fetch_public_page(url)
            if html is None:
                return []

            soup = BeautifulSoup(html, "html.parser")
            raw_para = ""
            for para in soup.find_all("p"):
                text = para.get_text(separator=" ").strip()
                if text:
                    text = " ".join(text.split())
                    text = unicodedata.normalize("NFKD", text)
                    text = re.sub(r'[\n\t]', '', text)
                    raw_para += ' ' + text

            if not raw_para.strip() or len(raw_para) < 50:
                logging.warning(f"Possible bot detection on {url} — no content found")
                return []

            bot_patterns = [
                r"please enable javascript", r"access denied",
                r"are you a robot", r"verify you are human", r"captcha"
            ]
            for pattern in bot_patterns:
                if re.search(pattern, raw_para, re.IGNORECASE):
                    logging.warning(f"Bot detection triggered on {url}")
                    return []

            return self._split_into_sentences(raw_para)

        except requests.exceptions.Timeout:
            logging.warning(f"Timeout while accessing {url}")
            return []
        except Exception as e:
            logging.error(f"Error accessing {url}: {str(e)}")
            return []

    def _split_into_sentences(self, text):
        abbreviations = {
            'dr.': 'doctor', 'mr.': 'mister', 'bro.': 'brother',
            'mrs.': 'mistress', 'ms.': 'miss', 'jr.': 'junior',
            'sr.': 'senior', 'i.e.': 'for example', 'e.g.': 'for example',
            'vs.': 'versus'
        }
        for abbr, full in abbreviations.items():
            text = text.replace(abbr, full)
        sentences = re.split(r'(?<=[.!?])\s+(?=[A-Z])', text)
        return [s.strip() for s in sentences if s.strip()]

    def retrieve(self, queries: List[str]) -> List[Dict[str, Any]]:
        return [self._retrieve_single(q) for q in queries]


@tool
def search_retrieve_news(query: str, dataset: str):
    """
    Search for news/web articles relevant to the query and return extracted evidence.

    Args:
        query:   The search query string.
        dataset: "live" for production (no date limit), or a benchmark
                 name (feverous | hover | scifact) to cap evidence dates.

    Returns:
        A string with the article title, snippet, and relevant extracted
        sentences, or an empty string when nothing is found.
    """
    try:
        result = SearchEngineRetriever(dataset).retrieve(queries=[query])
        return result[0] or ""
    except Exception:
        return ""
